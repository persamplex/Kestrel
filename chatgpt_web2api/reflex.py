"""Experimental, bounded DOM observation for authorized browser fixtures.

No credentials, network interception, mutations or private endpoints. The
supplied snapshot expression is evaluated before subscribing, and observers
are detached while sampling to avoid self-notification by legacy probes.
"""
import json

def observation_expression(snapshot, previous=None, wait_ms=350):
    wait_ms = max(0, min(350, int(wait_ms)))
    return """(() => {
      const previous = """ + json.dumps(previous) + """;
      const waitMs = """ + str(wait_ms) + """;
      const sample = () => {
        let text = '', snapshot = null;
        try { text = ((document.body && document.body.innerText) || '').slice(0,4000); }
        catch (_) {}
        try { snapshot = (""" + snapshot + """); } catch (_) {}
        return JSON.stringify({text, snapshot});
      };
      const first = sample();
      if (first !== previous || !waitMs) return first;
      return new Promise(resolve => {
        let observer, timer, debounce, finished = false;
        const finish = value => {
          if (finished) return;
          finished = true;
          observer?.disconnect();
          clearTimeout(timer);
          clearTimeout(debounce);
          resolve(value);
        };
        const options = {subtree:true, childList:true, attributes:true, characterData:true};
        const check = () => {
          debounce = undefined;
          if (finished) return;
          observer.disconnect();
          const next = sample();
          if (next !== previous) finish(next);
          else observer.observe(document, options);
        };
        observer = new MutationObserver(() => {
          if (debounce === undefined) debounce = setTimeout(check, 16);
        });
        observer.observe(document, options);
        timer = setTimeout(() => {
          observer.disconnect();
          finish(sample());
        }, waitMs);
      });
    })()"""
