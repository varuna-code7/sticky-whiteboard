"""How fast does the whiteboard feel with many notes? Measured in a real browser.

It starts the real server with a throwaway database, fills a board with N notes,
then drives the real page with real mouse and keyboard events (open the board,
drag a note, pan, zoom, type, and watch other people move around) while it
records frame times, slow tasks and how long the browser spends on JavaScript,
layout and style work.

Setup (once):
    pip install playwright "python-socketio[client]" websocket-client
    python -m playwright install chromium

Run from the project folder:
    python perf/benchmark.py                       # 50, 200 and 300 notes
    python perf/benchmark.py --notes 200 --label before --json perf/before.json
    python perf/benchmark.py --notes 200 --label after  --json perf/after.json
    python perf/benchmark.py --compare perf/before.json perf/after.json

Numbers depend on your computer (and whether the browser can use the graphics
card), so compare runs made on the SAME machine.
"""
import argparse
import json
import math
import os
import random
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

PORT = 5000
URL = f'http://127.0.0.1:{PORT}'
WORDS = ('plan idea meeting design bug fix test ship review launch draft notes todo budget demo '
         'research user feedback sprint goal risk done later urgent team call update report').split()

# Runs inside the page before anything else: records the time between screen
# frames and every task that blocks the page for more than 50 ms.
RECORDER = """
(() => {
  const state = { recording: false, frames: [], last: null, long: [] };
  window.__perf = {
    start() { state.frames = []; state.long = []; state.last = null; state.recording = true; },
    stop() { state.recording = false; return { frames: state.frames, long: state.long }; },
  };
  const tick = (t) => {
    if (state.recording) { if (state.last !== null) state.frames.push(t - state.last); state.last = t; }
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
  try {
    new PerformanceObserver((list) => {
      for (const e of list.getEntries()) if (state.recording) state.long.push(e.duration);
    }).observe({ entryTypes: ['longtask'] });
  } catch (e) {}
})();
"""

FIND_NOTE_HANDLE = """
() => {
  const notes = [...document.querySelectorAll('.note')];
  for (let i = notes.length - 1; i >= 0; i--) {
    const el = notes[i], r = el.getBoundingClientRect();
    if (r.left < 20 || r.top < 90 || r.right > innerWidth - 20 || r.bottom > innerHeight - 20) continue;
    for (const [dx, dy] of [[6, 6], [r.width - 6, 6], [6, r.height - 6], [r.width / 2, 5]]) {
      const x = r.left + dx, y = r.top + dy;
      if (document.elementFromPoint(x, y) === el) return { x, y };
    }
  }
  return null;
}
"""

FIND_EMPTY_SPOT = """
() => {
  for (let x = innerWidth - 10; x > innerWidth - 200; x -= 25)
    for (let y = innerHeight - 10; y > 120; y -= 40) {
      const t = document.elementFromPoint(x, y);
      if (t && (t.id === 'board' || t.id === 'boardCanvas')) return { x, y };
    }
  return null;
}
"""

FIND_TEXTAREA = """
() => {
  for (const ta of [...document.querySelectorAll('.note textarea')].reverse()) {
    const r = ta.getBoundingClientRect();
    if (r.left < 20 || r.top < 90 || r.right > innerWidth - 20 || r.bottom > innerHeight - 20) continue;
    const x = r.left + r.width / 2, y = r.top + r.height / 2;
    if (document.elementFromPoint(x, y) === ta) return { x, y };
  }
  return null;
}
"""


# ------------------------------------------------------------------ server + data

def start_server(db_path, log_path):
    try:
        urllib.request.urlopen(URL, timeout=1)
        sys.exit(f'Something is already running on port {PORT}. Stop it (Ctrl+C in its window) and try again.')
    except OSError:
        pass
    env = dict(os.environ, WHITEBOARD_DB=db_path, PYTHONUNBUFFERED='1')
    code = f"import server; server.socketio.run(server.app, host='127.0.0.1', port={PORT}, allow_unsafe_werkzeug=True)"
    proc = subprocess.Popen([sys.executable, '-c', code], cwd=ROOT, env=env,
                            stdout=open(log_path, 'w'), stderr=subprocess.STDOUT)
    for _ in range(100):
        try:
            urllib.request.urlopen(URL, timeout=1)
            return proc
        except OSError:
            time.sleep(0.2)
    proc.kill()
    sys.exit('The server did not start. See ' + log_path)


def seed_board(db_path, room, count):
    """Put `count` realistic notes on a board: mixed types, short texts, crowded into the screen."""
    from storage import BoardStore
    rnd = random.Random(42)
    store = BoardStore(db_path)
    now = int(time.time() * 1000) - 60_000
    for i in range(count):
        note_type = rnd.choices(['sticky', 'paper', 'slide'], [0.7, 0.15, 0.15])[0]
        store.save_note(room, {
            'id': f'perf-note-{i}',
            'x': rnd.uniform(10, 1000), 'y': rnd.uniform(10, 560),
            'text': ' '.join(rnd.choice(WORDS) for _ in range(rnd.randint(5, 40))),
            'updatedAt': now + i,
            'rotation': round(rnd.uniform(-3, 3), 1) if note_type == 'sticky' else 0,
            'colorIndex': rnd.randrange(4), 'noteType': note_type,
        })
    store.close()


# ------------------------------------------------------------------ measuring

def cdp_metrics(cdp):
    return {m['name']: m['value'] for m in cdp.send('Performance.getMetrics')['metrics']}


def percentile(values, p):
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(p / 100 * len(ordered)) - 1)]


def measure(page, cdp, action):
    """Run `action` while recording frame times and browser work."""
    before = cdp_metrics(cdp)
    page.evaluate('window.__perf.start()')
    started = time.perf_counter()
    action()
    wall = time.perf_counter() - started
    recorded = page.evaluate('window.__perf.stop()')
    after = cdp_metrics(cdp)
    frames, long_tasks = recorded['frames'], recorded['long']

    def per_second(name):
        return round((after[name] - before[name]) * 1000 / wall, 1)

    return {
        'fps': round(len(frames) / (sum(frames) / 1000), 1) if frames else 0,
        'frame_p50_ms': round(percentile(frames, 50), 1),
        'frame_p95_ms': round(percentile(frames, 95), 1),
        'frame_max_ms': round(max(frames), 1) if frames else 0,
        'janky_pct': round(100 * sum(1 for f in frames if f > 25) / len(frames), 1) if frames else 0,
        'long_tasks': len(long_tasks),
        'script_ms_per_s': per_second('ScriptDuration'),
        'layout_ms_per_s': per_second('LayoutDuration'),
        'style_ms_per_s': per_second('RecalcStyleDuration'),
        'busy_ms_per_s': per_second('TaskDuration'),
    }


def top_functions(profile, limit=6):
    """Where did the JavaScript spend its time? (needs --profile)"""
    nodes = {n['id']: n for n in profile['nodes']}
    self_time = {}
    for node_id, delta in zip(profile['samples'], profile['timeDeltas']):
        frame = nodes[node_id]['callFrame']
        key = f"{frame['functionName'] or '(anonymous)'} {os.path.basename(frame['url']) or ''}:{frame['lineNumber'] + 1}"
        self_time[key] = self_time.get(key, 0) + delta
    total = sum(self_time.values()) or 1
    ranked = sorted(self_time.items(), key=lambda kv: -kv[1])[:limit]
    return [(name, round(t / 1000, 1), round(100 * t / total)) for name, t in ranked]


# ------------------------------------------------------------------ scenarios

def run_remote_users(room, count, seconds):
    """Other people on the board: 5 moving their cursors, 2 of them also dragging notes."""
    import socketio
    stop_at = time.time() + seconds
    rnd = random.Random(7)

    def user(index):
        client = socketio.Client()
        client.connect(URL, transports=['websocket'])
        client.emit('join', {'room': room, 'name': f'Remote{index}'})
        time.sleep(0.3)
        while time.time() < stop_at:
            client.emit('cursor_move', {'x': rnd.uniform(0, 1100), 'y': rnd.uniform(0, 650)})
            if index < 2:
                client.emit('note_moved', {'id': f'perf-note-{rnd.randrange(count)}',
                                           'x': rnd.uniform(10, 1000), 'y': rnd.uniform(10, 560),
                                           'updatedAt': int(time.time() * 1000)})
            time.sleep(0.05)
        client.disconnect()

    threads = [threading.Thread(target=user, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    return threads


def benchmark_board(browser, count, profile_drag):
    room = f'perf{count}'
    result = {'notes': count}
    context = browser.new_context(viewport={'width': 1280, 'height': 800})
    context.add_init_script("localStorage.setItem('whiteboard_username', 'Bench');")
    context.add_init_script(RECORDER)
    page = context.new_page()
    cdp = context.new_cdp_session(page)
    cdp.send('Performance.enable')
    url = f'{URL}/?room={room}'

    def load(label):
        started = time.perf_counter()
        page.goto(url, wait_until='commit')
        page.wait_for_function(f"document.querySelectorAll('.note').length >= {count}", polling=10, timeout=60000)
        in_dom = (time.perf_counter() - started) * 1000
        page.evaluate('new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
        painted = (time.perf_counter() - started) * 1000
        result[f'{label}_notes_in_page_ms'] = round(in_dom)
        result[f'{label}_first_paint_ms'] = round(painted)

    load('open')                      # first visit: everything comes from the server
    page.wait_for_timeout(500)
    load('reopen')                    # second visit: notes come from this device, then merge with the server
    page.wait_for_timeout(800)

    page_metrics = cdp_metrics(cdp)
    result['dom_nodes'] = int(page_metrics['Nodes'])
    result['js_heap_mb'] = round(page_metrics['JSHeapUsedSize'] / 1e6, 1)
    result['save_to_device_ms'] = page.evaluate(
        "(() => { const t = performance.now(); for (let i = 0; i < 20; i++) saveToLocalStorage(); return (performance.now() - t) / 20; })()")
    result['save_to_device_ms'] = round(result['save_to_device_ms'], 2)
    result['saved_kb'] = round(page.evaluate("localStorage.getItem(NOTES_KEY).length") / 1024, 1)

    scenarios = {}
    scenarios['idle'] = measure(page, cdp, lambda: time.sleep(2))

    # --- drag one note across the board with the real mouse
    handle = page.evaluate(FIND_NOTE_HANDLE)
    if handle:
        def drag():
            page.mouse.move(handle['x'], handle['y'])
            page.mouse.down()
            for step in range(1, 151):
                t = step / 150
                page.mouse.move(handle['x'] + 250 * math.sin(2 * math.pi * t), handle['y'] + 100 * t)
                time.sleep(0.016)
            page.mouse.up()
        if profile_drag:
            cdp.send('Profiler.enable')
            cdp.send('Profiler.start')
        scenarios['drag_a_note'] = measure(page, cdp, drag)
        if profile_drag:
            result['drag_hot_functions'] = top_functions(cdp.send('Profiler.stop')['profile'])
    page.wait_for_timeout(300)

    # --- pan the board by dragging empty space
    spot = page.evaluate(FIND_EMPTY_SPOT)
    if spot:
        def pan():
            page.mouse.move(spot['x'], spot['y'])
            page.mouse.down()
            for step in range(1, 151):
                t = step / 150
                page.mouse.move(spot['x'] - 400 * t, spot['y'] - 150 * math.sin(math.pi * t))
                time.sleep(0.016)
            page.mouse.up()
        scenarios['pan_the_board'] = measure(page, cdp, pan)

    # --- zoom in and out with the wheel
    def zoom():
        page.mouse.move(640, 450)
        for _ in range(12):
            page.mouse.wheel(0, -100)
            time.sleep(0.03)
        for _ in range(12):
            page.mouse.wheel(0, 100)
            time.sleep(0.03)
    scenarios['zoom_in_and_out'] = measure(page, cdp, zoom)

    # --- type into a note
    page.evaluate('canvasState.panX = 0; canvasState.panY = 0; canvasState.scale = 1; applyCanvasTransform();')
    page.wait_for_timeout(200)
    box = page.evaluate(FIND_TEXTAREA)
    if box:
        def typing():
            page.mouse.click(box['x'], box['y'])
            page.keyboard.type('typing into a note while the board is full of other notes', delay=25)
        scenarios['type_in_a_note'] = measure(page, cdp, typing)
        page.keyboard.press('Escape')
        page.mouse.click(1250, 700)

    # --- other people moving around
    threads = run_remote_users(room, count, 4.5)
    time.sleep(0.8)
    scenarios['5_other_people_active'] = measure(page, cdp, lambda: time.sleep(3.2))
    for t in threads:
        t.join()

    result['scenarios'] = scenarios
    context.close()
    return result


# ------------------------------------------------------------------ output

COLUMNS = [('fps', 'fps'), ('frame_p95_ms', 'p95 frame ms'), ('frame_max_ms', 'worst ms'), ('janky_pct', 'janky %'),
           ('long_tasks', 'slow tasks'), ('script_ms_per_s', 'script ms/s'), ('layout_ms_per_s', 'layout ms/s'),
           ('style_ms_per_s', 'style ms/s')]


def print_report(results):
    for r in results:
        print(f"\n=== {r['notes']} notes ===")
        print(f"  open the board (from the server):  notes on page {r['open_notes_in_page_ms']} ms, painted {r['open_first_paint_ms']} ms")
        print(f"  open it again (saved on device):   notes on page {r['reopen_notes_in_page_ms']} ms, painted {r['reopen_first_paint_ms']} ms")
        print(f"  page size: {r['dom_nodes']} DOM nodes, {r['js_heap_mb']} MB JS memory; "
              f"saving to the device takes {r['save_to_device_ms']} ms ({r['saved_kb']} KB)")
        header = f"  {'what you do':<24}" + ''.join(f'{title:>14}' for _, title in COLUMNS)
        print(header)
        print('  ' + '-' * (len(header) - 2))
        for name, s in r['scenarios'].items():
            print(f"  {name:<24}" + ''.join(f'{s[key]:>14}' for key, _ in COLUMNS))
        if r.get('drag_hot_functions'):
            print('  where JavaScript spent its time while dragging (self ms, share):')
            for name, ms, pct in r['drag_hot_functions']:
                print(f'     {pct:>3}%  {ms:>7} ms  {name}')


def compare(before_path, after_path):
    before = {r['notes']: r for r in json.load(open(before_path))['results']}
    after = {r['notes']: r for r in json.load(open(after_path))['results']}
    for count in sorted(set(before) & set(after)):
        b, a = before[count], after[count]
        print(f'\n=== {count} notes: before -> after ===')
        for key in ('open_first_paint_ms', 'reopen_first_paint_ms', 'save_to_device_ms'):
            print(f'  {key:<28}{b[key]:>10} -> {a[key]:<10}')
        for scenario in b['scenarios']:
            if scenario in a['scenarios']:
                bs, as_ = b['scenarios'][scenario], a['scenarios'][scenario]
                print(f"  {scenario:<24} p95 frame {bs['frame_p95_ms']:>6} -> {as_['frame_p95_ms']:<6}  "
                      f"fps {bs['fps']:>5} -> {as_['fps']:<5}  janky {bs['janky_pct']:>5}% -> {as_['janky_pct']}%  "
                      f"busy {bs['busy_ms_per_s']:>6} -> {as_['busy_ms_per_s']} ms/s")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--notes', type=int, nargs='+', default=[50, 200, 300], help='board sizes to test')
    parser.add_argument('--label', default='run')
    parser.add_argument('--json', help='save the numbers to this file')
    parser.add_argument('--profile', action='store_true', help='also show which functions were slowest while dragging')
    parser.add_argument('--compare', nargs=2, metavar=('BEFORE', 'AFTER'))
    args = parser.parse_args()

    if args.compare:
        return compare(*args.compare)

    from playwright.sync_api import sync_playwright
    workdir = tempfile.mkdtemp(prefix='whiteboard-perf-')
    db_path = os.path.join(workdir, 'perf.db')
    for count in args.notes:
        seed_board(db_path, f'perf{count}', count)
    server = start_server(db_path, os.path.join(workdir, 'server.log'))
    results = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            print(f'Browser: Chromium {browser.version} (headless). Measuring {args.notes} notes...')
            for count in args.notes:
                print(f'  ... {count} notes', flush=True)
                results.append(benchmark_board(browser, count, args.profile))
            browser.close()
    finally:
        server.terminate()
    print_report(results)
    if args.json:
        with open(args.json, 'w') as f:
            json.dump({'label': args.label, 'when': time.strftime('%Y-%m-%d %H:%M'), 'results': results}, f, indent=2)
        print(f'\nSaved to {args.json}')


if __name__ == '__main__':
    main()