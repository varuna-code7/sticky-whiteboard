// Safety features in the browser:
//   * messages from the server ("this board is full", "too many messages")
//   * board passwords: a lock button, a password pop-up, and asking for the
//     password when you open a protected board
//
// Uses globals from app.js: socket, roomId, joinRoom, removeNoteLocally.
// Like call.js, it builds the pieces it needs by itself, so an old index.html
// or style.css can't break it.

window.__safetyLoaded = true;

(function () {
  if (typeof socket === 'undefined' || typeof roomId === 'undefined') return;

  // ---------------------------------------------------------------- password for THIS tab
  // Kept in sessionStorage: it disappears when the tab is closed, and it is
  // what lets the page rejoin a protected board after a reconnect.
  const PASSWORD_KEY = 'whiteboard_pw_' + roomId;

  function readPassword() {
    try { return sessionStorage.getItem(PASSWORD_KEY) || ''; } catch (e) { return ''; }
  }
  function storePassword(password) {
    try {
      if (password) sessionStorage.setItem(PASSWORD_KEY, password);
      else sessionStorage.removeItem(PASSWORD_KEY);
    } catch (e) { /* storage blocked: the password just has to be typed again */ }
  }
  window.getSavedPassword = readPassword;      // app.js asks for it when joining

  // ---------------------------------------------------------------- styles
  if (!document.getElementById('safety-styles')) {
    const style = document.createElement('style');
    style.id = 'safety-styles';
    style.textContent = `
      #passwordDialog { display:none; position:fixed; inset:0; z-index:10002; background:rgba(0,0,0,0.55);
        align-items:center; justify-content:center; }
      #passwordDialog.open { display:flex; }
      #passwordDialog .pw-card { background:#fff; color:#2B2520; border-radius:10px; padding:24px; width:340px;
        max-width:90vw; font-family:Inter,Arial,sans-serif; box-shadow:0 20px 50px rgba(0,0,0,0.4); }
      #passwordDialog h2 { margin:0 0 6px; font-size:18px; }
      #passwordDialog p { margin:0 0 14px; font-size:13px; color:#6b6258; line-height:1.4; }
      #passwordDialog input { width:100%; box-sizing:border-box; padding:10px 12px; font-size:15px;
        border:1.5px solid #cfc7bb; border-radius:6px; margin-bottom:8px; font-family:inherit; }
      #passwordDialog input:focus { outline:none; border-color:#3a86ff; }
      #passwordDialog .pw-error { min-height:18px; margin:0 0 8px; color:#c0392b; font-size:13px; }
      #passwordDialog .pw-buttons { display:flex; gap:8px; justify-content:flex-end; }
      #passwordDialog button { padding:9px 16px; font-size:14px; font-weight:600; border:none; border-radius:6px; cursor:pointer; }
      #passwordDialog .pw-cancel { background:#e9e4da; color:#2B2520; }
      #passwordDialog .pw-submit { background:#3a86ff; color:#fff; }
    `;
    document.head.appendChild(style);
  }

  // ---------------------------------------------------------------- notice bar (messages from the server)
  let noticeTimer = null;
  function showNotice(message) {
    console.log('[safety]', message);
    let bar = document.getElementById('safetyNotice');
    if (!bar) {
      bar = document.createElement('div');
      bar.id = 'safetyNotice';
      // Inline styles on purpose: visible even if style.css is an old copy
      bar.style.cssText =
        'position:fixed;top:64px;left:50%;transform:translateX(-50%);z-index:2147483000;' +
        'max-width:min(520px,92vw);padding:12px 18px;background:#2B2520;color:#fff;' +
        'border-left:4px solid #FF9B9B;border-radius:8px;font:14px/1.4 Inter,Arial,sans-serif;' +
        'box-shadow:0 10px 30px rgba(0,0,0,0.4);';
      document.body.appendChild(bar);
    }
    bar.textContent = message;               // text, never HTML
    bar.style.display = 'block';
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => { bar.style.display = 'none'; }, 9000);
  }

  // ---------------------------------------------------------------- password dialog
  const dialog = document.createElement('div');
  dialog.id = 'passwordDialog';
  dialog.innerHTML =
    '<div class="pw-card">' +
    '<h2 class="pw-title"></h2><p class="pw-message"></p>' +
    '<input class="pw-input" type="password" maxlength="64" autocomplete="off" placeholder="Password">' +
    '<div class="pw-error"></div>' +
    '<div class="pw-buttons"><button class="pw-cancel" type="button">Cancel</button>' +
    '<button class="pw-submit" type="button"></button></div></div>';
  document.body.appendChild(dialog);

  const titleEl = dialog.querySelector('.pw-title');
  const messageEl = dialog.querySelector('.pw-message');
  const inputEl = dialog.querySelector('.pw-input');
  const errorEl = dialog.querySelector('.pw-error');
  const cancelBtn = dialog.querySelector('.pw-cancel');
  const submitBtn = dialog.querySelector('.pw-submit');
  let currentOptions = null;

  function closeDialog() {
    dialog.classList.remove('open');
    inputEl.value = '';
    currentOptions = null;
  }

  // options: { title, message, submitLabel, allowEmpty, error, onSubmit(password), cancellable }
  function askPassword(options) {
    currentOptions = options;
    titleEl.textContent = options.title;
    messageEl.textContent = options.message || '';
    errorEl.textContent = options.error || '';
    submitBtn.textContent = options.submitLabel || 'OK';
    cancelBtn.style.display = options.cancellable === false ? 'none' : '';
    inputEl.value = '';
    dialog.classList.add('open');
    inputEl.focus();
  }

  function submitDialog() {
    if (!currentOptions) return;
    const password = inputEl.value;
    if (!password && !currentOptions.allowEmpty) {
      errorEl.textContent = 'Please type a password.';
      return;
    }
    const onSubmit = currentOptions.onSubmit;
    closeDialog();
    onSubmit(password);
  }

  submitBtn.addEventListener('click', submitDialog);
  cancelBtn.addEventListener('click', closeDialog);
  inputEl.addEventListener('keydown', (e) => {
    if (e.key === 'Enter') submitDialog();
    if (e.key === 'Escape' && currentOptions && currentOptions.cancellable !== false) closeDialog();
  });

  // ---------------------------------------------------------------- lock button in the top bar
  let boardProtected = false;
  let lockBtn = document.getElementById('lockBtn');
  if (!lockBtn) {
    lockBtn = document.createElement('button');
    lockBtn.id = 'lockBtn';
    const anchor = document.getElementById('shareBtn');
    const bar = document.getElementById('toolbarLeft') || document.getElementById('toolbar');
    if (anchor && anchor.parentNode) anchor.parentNode.insertBefore(lockBtn, anchor.nextSibling);
    else if (bar) bar.appendChild(lockBtn);
  }

  function updateLockButton() {
    lockBtn.textContent = boardProtected ? '🔒 Protected' : '🔓 Protect';
    lockBtn.title = boardProtected
      ? 'This board needs a password. Click to change or remove it.'
      : 'Protect this board with a password';
  }
  updateLockButton();

  lockBtn.addEventListener('click', () => {
    if (!socket.connected) {
      showNotice('You are offline. Connect first, then change the password.');
      return;
    }
    askPassword({
      title: boardProtected ? 'Change or remove the password' : 'Protect this board',
      message: boardProtected
        ? 'Type a new password, or leave it empty to remove the protection.'
        : 'Only people who know the password will be able to join. Use 4 to 64 characters, and share it only with people you trust.',
      submitLabel: boardProtected ? 'Save' : 'Protect',
      allowEmpty: boardProtected,
      onSubmit: (password) => {
        socket.emit('set_password', { password }, (reply) => {
          if (reply && reply.status === 'ok') {
            storePassword(password);        // so this tab can rejoin after a reconnect
            showNotice(reply.protected
              ? 'This board is now protected. Share the password only with people you trust.'
              : 'The password was removed. Anyone with the link can join.');
          } else {
            showNotice((reply && reply.message) || 'Could not change the password.');
          }
        });
      },
    });
  });

  // ---------------------------------------------------------------- messages from the server
  socket.on('board_info', (info) => {
    boardProtected = !!(info && info.protected);
    updateLockButton();
  });

  socket.on('join_denied', (info) => {
    const reason = info && info.reason;
    if (reason === 'password_required' || reason === 'wrong_password') {
      const wrong = reason === 'wrong_password';
      if (wrong) storePassword('');
      askPassword({
        title: 'This board is protected',
        message: 'Type the password to join.',
        error: wrong ? 'Wrong password. Please try again.' : '',
        submitLabel: 'Join',
        cancellable: false,
        onSubmit: (password) => { storePassword(password); joinRoom(); },
      });
    } else if (reason === 'too_many_attempts') {
      showNotice('Too many wrong passwords. Please wait a few minutes and try again.');
    } else if (reason === 'room_full') {
      showNotice('This board is full. Please try again later.');
    } else {
      showNotice('The server could not open this board right now. Please try again soon.');
    }
  });

  socket.on('server_notice', (info) => {
    if (!info) return;
    if (info.message) showNotice(info.message);
    // The note you just made was refused: take it off your screen too
    if (info.noteId && typeof removeNoteLocally === 'function') removeNoteLocally(info.noteId);
  });
})();

