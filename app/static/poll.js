/* pollEvery: setInterval for pages that ask the server for updates.
 *
 * A plain setInterval keeps firing while earlier requests are still waiting,
 * so a slow server gets more and more requests at once until it falls over
 * (this happened with a full room of Lone Bid tables). pollEvery:
 *
 *  - never starts a request while the last one from it is still waiting;
 *  - asks less often from a background tab (every `hiddenMs`, default 5 s);
 *  - backs off (2x, 4x ... up to 10 s) while `fn` keeps failing. A failure
 *    is `fn` throwing or returning false.
 *
 * It returns a normal interval id, so clearInterval(id) still stops it.
 */
(function () {
  "use strict";
  window.pollEvery = function pollEvery(fn, ms, opts) {
    const hiddenMs = Math.max(ms, (opts && opts.hiddenMs) || 5000);
    let inflight = false;
    let last = 0;
    let failures = 0;
    const tick = async () => {
      if (inflight) return;
      const wait = failures ? Math.min(10000, ms * 2 ** failures) : document.hidden ? hiddenMs : 0;
      if (Date.now() - last < wait) return;
      inflight = true;
      last = Date.now();
      try {
        failures = (await fn()) === false ? failures + 1 : 0;
      } catch (e) {
        failures += 1;
      } finally {
        inflight = false;
      }
    };
    return setInterval(tick, ms);
  };
})();
