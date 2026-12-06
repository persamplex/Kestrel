"""Bounded, event-driven DOM readiness for browser automation."""
import asyncio
import time


def observer_expression(predicate, timeout_ms):
    # MutationObserver handles hydration; resize/load and a low-frequency
    # fallback cover layout-only changes. All listeners are removed on exit.
    return """(() => new Promise(resolve => {
      let observer, deadline, fallback, finished = false;
      const finish = value => {
        if (finished) return;
        finished = true;
        observer?.disconnect();
        clearTimeout(deadline);
        clearInterval(fallback);
        removeEventListener('load', check, true);
        removeEventListener('resize', check);
        removeEventListener('focus', check, true);
        document.removeEventListener('visibilitychange', check);
        document.removeEventListener('selectionchange', check);
        removeEventListener('transitionend', check, true);
        for (const event of ['input','change','scroll','animationend','focusout']) removeEventListener(event,check,true);
        resolve(value);
      };
      const check = () => {
        try { if ((""" + predicate + """)()) finish(true); }
        catch (_) { /* wait for hydration */ }
      };
      observer = new MutationObserver(check);
      observer.observe(document, {subtree:true,childList:true,attributes:true,characterData:true});
      addEventListener('load',check,true);
      addEventListener('resize',check);
      addEventListener('focus',check,true);
      document.addEventListener('visibilitychange',check);
      document.addEventListener('selectionchange',check);
      addEventListener('transitionend',check,true);
      for (const event of ['input','change','scroll','animationend','focusout']) addEventListener(event,check,true);
      fallback = setInterval(check,250);
      deadline = setTimeout(()=>finish(false),""" + str(int(timeout_ms)) + """);
      check();
    }))()"""


async def wait_dom(driver, predicate, timeout=15):
    """Read-only wait, tolerant of transient execution-context replacement."""
    from .cdp_driver import CDPJSError
    end = time.monotonic() + timeout
    while (remaining := end - time.monotonic()) > 0:
        window = min(remaining, 3.0)
        try:
            async with asyncio.timeout(remaining):
                if await driver._js_strict(
                    observer_expression(predicate, max(1, int(window * 1000))),
                    timeout=min(remaining, window + .75)
                ) is True:
                    return True
        except (CDPJSError, TimeoutError):
            # Back off only for transient transport/context errors, never
            # after an ordinary observer timeout.
            if end > time.monotonic():
                await asyncio.sleep(min(.08, max(0, end-time.monotonic())))
    return False
