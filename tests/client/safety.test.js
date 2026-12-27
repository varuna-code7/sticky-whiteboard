'use strict';
const { test, afterEach } = require('node:test');
const assert = require('node:assert/strict');
const { setupPages } = require('./helpers');

const make = setupPages(afterEach);

const dialogOpen = (p) => p.$('#passwordDialog').classList.contains('open');
const notice = (p) => {
  const bar = p.d.getElementById('safetyNotice');
  return bar && bar.style.display !== 'none' ? bar.textContent : null;
};
const typeInDialog = (p, text) => { p.$('#passwordDialog .pw-input').value = text; };

// ---------------------------------------------------------------- asking for the password

test('a protected board asks for the password instead of opening', async () => {
  const p = make();
  await p.fire('join_denied', { room: 'testroom', reason: 'password_required' });

  assert.ok(dialogOpen(p));
  assert.match(p.$('#passwordDialog .pw-title').textContent, /protected/i);
  assert.equal(p.$('#passwordDialog .pw-cancel').style.display, 'none');       // no way to skip it
});

test('typing the password joins again with it, and remembers it for this tab', async () => {
  const p = make();
  await p.fire('join_denied', { room: 'testroom', reason: 'password_required' });
  p.clearSent();

  typeInDialog(p, 'secret-pass');
  p.click('#passwordDialog .pw-submit');

  assert.ok(!dialogOpen(p));
  assert.deepEqual(p.sentOf('join'), [{ room: 'testroom', name: 'Muthu', password: 'secret-pass' }]);
  assert.equal(p.w.sessionStorage.getItem('whiteboard_pw_testroom'), 'secret-pass');
});

test('Enter key submits the password', async () => {
  const p = make();
  await p.fire('join_denied', { room: 'testroom', reason: 'password_required' });
  p.clearSent();
  typeInDialog(p, 'secret-pass');
  p.$('#passwordDialog .pw-input').dispatchEvent(new p.w.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  assert.equal(p.sentOf('join').length, 1);
});

test('a wrong password asks again, says so, and forgets the bad one', async () => {
  const p = make({ session: { whiteboard_pw_testroom: 'old-guess' } });
  await p.fire('join_denied', { room: 'testroom', reason: 'wrong_password' });

  assert.ok(dialogOpen(p));
  assert.match(p.$('#passwordDialog .pw-error').textContent, /wrong password/i);
  assert.equal(p.w.sessionStorage.getItem('whiteboard_pw_testroom'), null);
});

test('an empty password is not sent', async () => {
  const p = make();
  await p.fire('join_denied', { room: 'testroom', reason: 'password_required' });
  p.clearSent();

  typeInDialog(p, '');
  p.click('#passwordDialog .pw-submit');

  assert.ok(dialogOpen(p));
  assert.match(p.$('#passwordDialog .pw-error').textContent, /type a password/i);
  assert.deepEqual(p.sentOf('join'), []);
});

test('the saved password is sent automatically when reconnecting', async () => {
  const p = make({ session: { whiteboard_pw_testroom: 'secret-pass' } });
  await p.fire('connect');
  assert.deepEqual(p.sentOf('join'), [{ room: 'testroom', name: 'Muthu', password: 'secret-pass' }]);
});

test('an open board is joined without any password field', async () => {
  const p = make();
  await p.fire('connect');
  assert.deepEqual(p.sentOf('join'), [{ room: 'testroom', name: 'Muthu' }]);
});

test('the page still joins normally if safety.js is missing', async () => {
  const p = make({ files: ['app.js'] });
  await p.fire('connect');
  assert.deepEqual(p.sentOf('join'), [{ room: 'testroom', name: 'Muthu' }]);
  assert.deepEqual(p.errors, []);
});

// ---------------------------------------------------------------- other refusals

test('too many wrong passwords, a full board and an unavailable board show a message, not a dialog', async () => {
  const expected = { too_many_attempts: /too many wrong/i, room_full: /full/i, unavailable: /could not open/i };
  for (const [reason, pattern] of Object.entries(expected)) {
    const p = make();
    await p.fire('join_denied', { room: 'testroom', reason });
    assert.match(notice(p), pattern, reason);
    assert.ok(!dialogOpen(p), reason);
  }
});

// ---------------------------------------------------------------- the lock button

test('the lock button shows whether the board is protected', async () => {
  const p = make();
  assert.match(p.$('#lockBtn').textContent, /Protect/);
  assert.ok(!/Protected/.test(p.$('#lockBtn').textContent));

  await p.fire('board_info', { protected: true });
  assert.match(p.$('#lockBtn').textContent, /Protected/);

  await p.fire('board_info', { protected: false });
  assert.ok(!/Protected/.test(p.$('#lockBtn').textContent));
});

test('protecting a board sends the password and remembers it for this tab', () => {
  const p = make();
  p.click('#lockBtn');
  assert.ok(dialogOpen(p));
  assert.match(p.$('#passwordDialog .pw-title').textContent, /Protect this board/);

  typeInDialog(p, 'abcd1234');
  p.click('#passwordDialog .pw-submit');
  const emitted = p.lastEmit('set_password');
  assert.deepEqual(emitted.data, { password: 'abcd1234' });

  emitted.ack({ status: 'ok', protected: true });
  assert.match(notice(p), /now protected/i);
  assert.equal(p.w.sessionStorage.getItem('whiteboard_pw_testroom'), 'abcd1234');
});

test('a refused password shows the server\u2019s reason and is not remembered', () => {
  const p = make();
  p.click('#lockBtn');
  typeInDialog(p, 'abc');
  p.click('#passwordDialog .pw-submit');

  p.lastEmit('set_password').ack({ status: 'error', message: 'The password must be at least 4 characters.' });

  assert.match(notice(p), /at least 4 characters/);
  assert.equal(p.w.sessionStorage.getItem('whiteboard_pw_testroom'), null);
});

test('on a protected board the same button changes or removes the password', async () => {
  const p = make({ session: { whiteboard_pw_testroom: 'old-pass' } });
  await p.fire('board_info', { protected: true });
  p.click('#lockBtn');
  assert.match(p.$('#passwordDialog .pw-title').textContent, /Change or remove/);

  typeInDialog(p, '');                                   // empty = remove
  p.click('#passwordDialog .pw-submit');
  const emitted = p.lastEmit('set_password');
  assert.deepEqual(emitted.data, { password: '' });

  emitted.ack({ status: 'ok', protected: false });
  assert.match(notice(p), /removed/i);
  assert.equal(p.w.sessionStorage.getItem('whiteboard_pw_testroom'), null);
});

test('the lock button does nothing but explain when you are offline', () => {
  const p = make({ connected: false });
  p.click('#lockBtn');
  assert.ok(!dialogOpen(p));
  assert.match(notice(p), /offline/i);
  assert.deepEqual(p.sentOf('set_password'), []);
});

test('Cancel closes the password dialog without sending anything', () => {
  const p = make();
  p.click('#lockBtn');
  p.click('#passwordDialog .pw-cancel');
  assert.ok(!dialogOpen(p));
  assert.deepEqual(p.sentOf('set_password'), []);
});

// ---------------------------------------------------------------- messages from the server

test('a refused note disappears from your screen and you are told why', async () => {
  const p = make();
  p.run("createNote(1, 1, 'too many', 'n-extra')");
  assert.equal(p.noteEls().length, 1);

  await p.fire('server_notice', { message: 'This board is full (300 notes max).', noteId: 'n-extra' });

  assert.equal(p.noteEls().length, 0);
  assert.match(notice(p), /board is full/);
});

test('a notice without a note just shows the message', async () => {
  const p = make();
  p.run("createNote(1, 1, 'stays', 'n1')");
  await p.fire('server_notice', { message: 'You were sending too many messages.' });
  assert.equal(p.noteEls().length, 1);
  assert.match(notice(p), /too many messages/);
});

test('server messages are shown as plain text, never as HTML', async () => {
  const p = make();
  await p.fire('server_notice', { message: '<img src=x onerror=alert(1)>' });
  assert.equal(p.d.querySelectorAll('#safetyNotice img').length, 0);
  assert.match(notice(p), /<img src=x/);
});

test('a broken server message does not crash the page', async () => {
  const p = make();
  await p.fire('server_notice', null);
  await p.fire('join_denied', null);
  await p.fire('board_info', null);
  assert.deepEqual(p.errors, []);
});

// ---------------------------------------------------------------- note size

test('note text boxes stop at the same length the server allows', () => {
  const p = make();
  p.run("createNote(1, 1, '', 'n1')");
  assert.equal(p.$('.note textarea').maxLength, 10000);
});