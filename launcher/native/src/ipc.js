(() => {
  if (window !== window.top || location.hostname !== 'dsor-launcher.localhost') return;
  let counter = 0;
  const pending = new Map();
  const gameListeners = new Set();
  const call = (method, argument) => new Promise((resolve, reject) => {
    const id = ++counter;
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(new Error('Launcher request expired'));
    }, 45000);
    pending.set(id, value => {
      clearTimeout(timer);
      resolve(value);
    });
    window.ipc.postMessage(JSON.stringify({ id, method, argument }));
  });
  window.dsorNativeReply = (id, value) => {
    const resolve = pending.get(id);
    if (resolve) {
      pending.delete(id);
      resolve(value);
    }
  };
  window.dsorNativeGame = running => {
    for (const callback of gameListeners) callback(running);
  };
  window.launcher = Object.freeze({
    state: () => call('state'),
    status: url => call('status', url),
    save: value => call('save', value),
    language: code => call('language', code),
    chooseClient: () => call('chooseClient'),
    login: value => call('login', value),
    register: value => call('register', value),
    logout: () => call('logout'),
    password: value => call('password', value),
    play: () => call('play'),
    windowCommand: value => call('windowCommand', value),
    onGame: callback => gameListeners.add(callback),
  });

  document.addEventListener('mousedown', event => {
    if (event.button !== 0 || event.target.closest('button, input, select, .locale-select')) return;
    const { clientX: x, clientY: y } = event;
    const edge = 5, left = x <= edge, right = x >= innerWidth - edge;
    const top = y <= edge, bottom = y >= innerHeight - edge;
    const resize = top ? (left ? 'nw' : right ? 'ne' : 'n')
      : bottom ? (left ? 'sw' : right ? 'se' : 's')
      : left ? 'w' : right ? 'e' : '';
    if (resize) {
      event.preventDefault();
      void call('windowCommand', `resize-${resize}`);
    } else if (event.target.closest('.topbar')) {
      event.preventDefault();
      void call('windowCommand', event.detail === 2 ? 'maximize' : 'drag');
    }
  });
})();
