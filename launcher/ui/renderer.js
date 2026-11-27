'use strict';

const $ = id => document.getElementById(id);
const desktop = window.launcher;
const { names, words } = window.dsorTranslations;
const feedback = new Map();
let locale = 'tr';
let currentView = 'home';
let creating = false;
let model = null;
let busy = '';
let serverState = 'checking';
let statusSequence = 0;

const errors = {
  fields: 'err_fields', invalidServer: 'invalidServer', invalidAccount: 'invalidAccount',
  invalidPassword: 'invalidPassword', clientMissing: 'client_path_invalid', offline: 'err_conn',
  invalidCredentials: 'invalidCredentials', accountDisabled: 'invalidCredentials',
  expired: 'expired', usernameTaken: 'usernameTaken', registrationClosed: 'registrationClosed',
  rateLimited: 'rateLimited', launchFailed: 'launchFailed', gameRunning: 'gameRunning',
  gameSettingsFailed: 'gameSettingsFailed',
};

function t(key, values = {}) {
  return (words[locale][key] || words.en[key] || words.en.actionFailed)
    .replace(/\{(\w+)\}/g, (_, name) => values[name] ?? '');
}

function message(id, key, kind = 'error') {
  const el = $(id);
  if (key) feedback.set(id, { key, kind }); else feedback.delete(id);
  el.hidden = !key;
  el.textContent = key ? t(key) : '';
  el.dataset.kind = kind;
}

function failure(id, result) {
  message(id, errors[result?.code] || 'actionFailed');
}

function applyLanguage(code) {
  locale = words[code] ? code : 'en';
  const tag = ({ zh: 'zh-Hans', tw: 'zh-Hant' })[locale] || locale;
  const direction = ['ar', 'fa'].includes(locale) ? 'rtl' : 'ltr';
  document.documentElement.lang = tag;
  document.querySelectorAll('[data-local-dir]').forEach(element => element.dir = direction);
  document.querySelectorAll('[data-t]').forEach(element => { element.textContent = t(element.dataset.t); });
  document.querySelectorAll('[data-label]').forEach(element => {
    const label = t(element.dataset.label);
    element.setAttribute('aria-label', label);
    element.title = label;
  });
  $('locale').value = locale;
  for (const [id, entry] of feedback) message(id, entry.key, entry.kind);
  render();
}

function render() {
  const signedIn = Boolean(model?.account);
  $('home').hidden = currentView !== 'home';
  $('settings').hidden = currentView !== 'settings';
  document.querySelectorAll('[data-view]').forEach(button => {
    const selected = button.dataset.view === currentView;
    button.classList.toggle('current', selected);
    if (selected) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  });
  $('auth-pane').hidden = signedIn;
  $('play-pane').hidden = !signedIn;
  $('auth-title').textContent = t(creating ? 'register' : 'login');
  $('auth-hint').textContent = model ? `${t('serverAddress')} · ${model.settings.server}` : '';
  $('auth-submit-label').textContent = t(busy === 'auth' ? 'connecting' : creating ? 'register' : 'login');
  $('switch-auth').textContent = t(creating ? 'to_login' : 'to_register');
  $('repeat-field').hidden = !creating;
  $('password-repeat').required = creating;
  $('password').autocomplete = creating ? 'new-password' : 'current-password';
  $('remember-row').hidden = model?.canRemember === false;
  $('auth-submit').disabled = !model || Boolean(busy);
  $('switch-auth').disabled = Boolean(busy);
  $('play-button').disabled = !model || Boolean(model.game) || Boolean(busy);
  $('play-label').textContent = t(busy === 'play' ? 'status_launching' : model?.game ? 'gameRunning' : 'play');
  $('logout').disabled = Boolean(busy || model?.game);
  $('change-password').disabled = Boolean(busy || model?.game);
  $('save-settings').disabled = !model || Boolean(busy);
  $('test-connection').disabled = Boolean(busy);
  $('save-password').disabled = Boolean(busy);
  $('locale').disabled = !model || Boolean(busy);
  if (signedIn) {
    $('account-name').textContent = model.account.username;
    $('avatar').textContent = model.account.username.slice(0, 1).toLocaleUpperCase();
  }
  $('server-status').dataset.state = serverState;
  $('server-label').textContent = t(({ online: 'realmOnline', offline: 'realmOffline', checking: 'realmChecking' })[serverState]);
  $('client-label').textContent = t(model?.clientReady ? 'clientReady' : 'clientNotSet');
  $('version').textContent = model ? `v${model.version}` : '';
}

function show(view) {
  if (currentView === view) return;
  currentView = view;
  if (view === 'settings' && model) fillSettings();
  render();
  $('panel').scrollTop = 0;
}

function fillSettings() {
  const { settings } = model;
  $('server').value = settings.server;
  $('client').value = settings.client;
  $('resolution').value = settings.resolution;
  $('minimize-on-play').checked = settings.minimizeOnPlay;
}

async function ping() {
  if (!model) return;
  const last = ++statusSequence;
  const result = await desktop.status().catch(() => null);
  if (last !== statusSequence) return;
  serverState = result?.success ? 'online' : 'offline';
  render();
}

async function withBusy(name, task) {
  if (!model || busy) return;
  busy = name;
  render();
  try {
    await task();
  } catch {
    const target = $('password-dialog').open ? 'password-feedback'
      : currentView === 'settings' ? 'settings-feedback' : 'home-feedback';
    failure(target, null);
  } finally {
    busy = '';
    render();
  }
}

function clearPasswords() {
  $('password').value = '';
  $('password-repeat').value = '';
  $('password').type = 'password';
  $('reveal').setAttribute('aria-pressed', 'false');
  $('reveal').querySelector('use').setAttribute('href', '#eye');
}

for (const [code, label] of Object.entries(names)) $('locale').add(new Option(label, code));
$('locale').addEventListener('change', () => withBusy('locale', async () => {
  const result = await desktop.language($('locale').value);
  if (!result.success) {
    $('locale').value = locale;
    failure(currentView === 'settings' ? 'settings-feedback' : 'home-feedback', result);
    return;
  }
  model.settings.language = result.value;
  applyLanguage(result.value);
}));
document.querySelectorAll('[data-view]').forEach(button => button.addEventListener('click', () => show(button.dataset.view)));
document.querySelectorAll('[data-command]').forEach(button => button.addEventListener('click', () => desktop.windowCommand(button.dataset.command)));

$('switch-auth').addEventListener('click', () => {
  creating = !creating;
  clearPasswords();
  message('home-feedback');
  render();
  $('username').focus();
});
$('reveal').addEventListener('click', () => {
  const showing = $('password').type === 'password';
  $('password').type = showing ? 'text' : 'password';
  $('reveal').setAttribute('aria-pressed', String(showing));
  $('reveal').querySelector('use').setAttribute('href', showing ? '#eye-off' : '#eye');
});
$('auth-form').addEventListener('submit', event => {
  event.preventDefault();
  void withBusy('auth', async () => {
    const password = $('password').value;
    if (creating && password !== $('password-repeat').value) {
      message('home-feedback', 'err_pw_match');
      return;
    }
    message('home-feedback', creating ? 'status_creating' : 'status_connecting', 'progress');
    const details = { username: $('username').value, password, remember: $('remember').checked };
    const result = await (creating ? desktop.register(details) : desktop.login(details));
    clearPasswords();
    if (!result.success) {
      if (result.accountCreated) {
        creating = false;
        message('home-feedback', 'accountCreated', 'success');
      } else failure('home-feedback', result);
      return;
    }
    model.account = result.value.account;
    creating = false;
    message('home-feedback', result.value.canRemember ? null : 'secureUnavailable');
    void ping();
  });
});
$('play-button').addEventListener('click', () => withBusy('play', async () => {
  message('home-feedback', 'status_launching', 'progress');
  const result = await desktop.play();
  if (!result.success) {
    if (result.code === 'expired') model.account = null;
    if (result.code === 'clientMissing') {
      model.clientReady = false;
      show('settings');
      failure('settings-feedback', result);
    }
    failure('home-feedback', result);
    return;
  }
  model.game = result.value.running;
  model.account = result.value.account;
  message('home-feedback');
}));
$('logout').addEventListener('click', () => withBusy('logout', async () => {
  const result = await desktop.logout();
  if (!result.success) return failure('home-feedback', result);
  model.account = null;
  message('home-feedback');
}));
$('change-password').addEventListener('click', () => {
  $('password-form').reset();
  message('password-feedback');
  $('password-dialog').showModal();
});
$('cancel-password').addEventListener('click', () => { if (!busy) $('password-dialog').close(); });
$('password-dialog').addEventListener('close', () => $('password-form').reset());
$('password-form').addEventListener('submit', event => {
  event.preventDefault();
  void withBusy('password', async () => {
    const newPassword = $('new-password').value;
    if (newPassword !== $('confirm-password').value) return message('password-feedback', 'err_pw_match');
    const result = await desktop.password({ password: $('old-password').value, newPassword });
    if (!result.success) return failure('password-feedback', result);
    model.account = null;
    $('password-dialog').close();
    message('home-feedback', 'passwordChanged', 'success');
  });
});

$('browse').addEventListener('click', () => withBusy('browse', async () => {
  const result = await desktop.chooseClient();
  if (!result.success) return failure('settings-feedback', result);
  if (result.value) $('client').value = result.value;
  message('settings-feedback');
}));
$('settings-form').addEventListener('submit', event => {
  event.preventDefault();
  void withBusy('settings', async () => {
    const result = await desktop.save({
      server: $('server').value, client: $('client').value, language: locale,
      resolution: $('resolution').value, minimizeOnPlay: $('minimize-on-play').checked,
    });
    if (!result.success) return failure('settings-feedback', result);
    model = result.value;
    fillSettings();
    message('settings-feedback', 'settings_saved', 'success');
    serverState = 'checking';
    void ping();
  });
});
$('test-connection').addEventListener('click', () => withBusy('status', async () => {
  message('settings-feedback', 'testing_connection', 'progress');
  const result = await desktop.status($('server').value);
  if (!result.success) return failure('settings-feedback', result);
  message('settings-feedback', 'connection_ok', 'success');
}));

desktop.onGame(running => {
  if (!model) return;
  model.game = running;
  render();
});
applyLanguage(locale);
desktop.state().then(result => {
  if (!result.success) return failure('home-feedback', result);
  model = result.value;
  applyLanguage(model.settings.language);
  fillSettings();
  void ping();
}).catch(() => failure('home-feedback', null));
setInterval(() => {
  if (!model) return;
  if (!model.game && model.account && model.account.expiresAt <= Date.now() / 1000) {
    model.account = null;
    message('home-feedback', 'expired');
  }
  if (!document.hidden) void ping();
  render();
}, 20000);
