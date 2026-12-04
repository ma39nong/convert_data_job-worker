// Shared by both workflow pages; only test results, never SSH credentials.
(function (root) {
  'use strict';
  const prefix = 'convest.ssh-test.v1:';
  const identity = target => JSON.stringify([String(target.host).trim(), String(target.user).trim(), Number(target.port)]);
  function get(target) {
    try {
      const value = JSON.parse(root.sessionStorage.getItem(prefix + identity(target)));
      return value && Number.isFinite(value.checkedAt) && typeof value.ok === 'boolean' ? value : null;
    } catch (_) { return null; }
  }
  async function check(target, send, force = false) {
    const previous = get(target);
    // Short-lived reuse across navigation; manual tests always contact the server.
    if (!force && previous && Date.now() - previous.checkedAt >= 0 && Date.now() - previous.checkedAt < 60000) return previous;
    let value;
    try { value = {ok: true, result: await send()}; }
    catch (error) { value = {ok: false, error: error.message}; }
    value.checkedAt = Date.now();
    try { root.sessionStorage.setItem(prefix + identity(target), JSON.stringify(value)); } catch (_) {}
    return value;
  }
  const time = value => new Date(value.checkedAt).toLocaleTimeString();
  root.SSHStatus = {identity, get, check, time};
})(window);
