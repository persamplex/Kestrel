"""Read-only probes for keyed turns in the ChatGPT web interface."""
import json

from .selectors import selectors

BASELINE = (
    "JSON.stringify({path:location.pathname, origin:location.origin, document:performance.timeOrigin, temporary:new URL(location.href).searchParams.get('temporary-chat')==='true', keys:Array.from(document.querySelectorAll("
    + json.dumps(selectors()["turn"]["root"])
    + "), n=>n.dataset.turnKey)})"
)

PROBE = r"""(function(base, prompt, pinned, selectors, uuid, anchor) {
  const clean = s => s.replace(/\s+/g,' ').trim();
  const path = location.pathname;
  const conv = p => (p.match(/(?:^|\/)c\/([^/]+)/) || [])[1] || null;
  const previous = conv(base.path), current = conv(path);
  const changed = path !== base.path;
  const differentConversation=!!(previous && current && previous !== current);
  const sameDocument=typeof base.document==='number' && base.document===performance.timeOrigin;
  const temporaryContinuation=base.temporary===true &&
    new URL(location.href).searchParams.get('temporary-chat')==='true' &&
    sameDocument && !!pinned && typeof anchor==='string' && !!anchor;
  if ((base.origin && base.origin !== location.origin) ||
      (differentConversation && !temporaryContinuation))
    return JSON.stringify({error:'active conversation changed'});
  const scope = document.querySelector('main') || document;
  const roots = [...scope.querySelectorAll(selectors.root)];
  const candidates = roots.filter(n => !base.keys.includes(n.dataset.turnKey) &&
    (!pinned || n.dataset.turnKey === pinned));
  const results = [];
  for (const root of candidates) {
    const state = root.querySelector(selectors.state);
    if (!state) continue;
    const user = [...state.querySelectorAll(selectors.user)]
      .find(n => clean(n.innerText) === clean(prompt));
    const accepted=user?.closest('[data-accepted-prompt-id]');
    const visibleAnchor=accepted && state.contains(accepted) ?
      accepted.getAttribute('data-accepted-prompt-id') : null;
    // A changed temporary URL is not sufficient. Require the exact same
    // previously pinned turn AND its stable visible prompt identity.
    if (differentConversation && (!user || !visibleAnchor || visibleAnchor!==anchor)) continue;
    const ids = [...state.querySelectorAll('[data-message-author-role=user][data-message-id], [data-message-author-role=user] [data-message-id]')].map(n=>n.dataset.messageId);
    if (uuid && ids.length && !ids.includes(uuid)) continue;
    const full = state.innerText;
    const marker = /(?:^|\n)\s*ChatGPT said:[ \t]*(?:\n[ \t]*)?/g;
    const matches = [...full.matchAll(marker)];
    const split = matches.length === 1 ? matches[0] : null;
    const prefix = split && full.slice(0,split.index).replace(/^\s*You said:\s*/,'');
    if (!(user && clean(user.innerText) === clean(prompt)) &&
        !(prefix && clean(prefix) === clean(prompt))) continue;
    const parts = [...state.querySelectorAll(selectors.assistant)]
      .filter(n => !n.closest('[data-message-author-role=user],.result-thinking,[data-markdown-copy=exclude]') &&
        (!user || (!user.contains(n) && (user.compareDocumentPosition(n) & 4))));
    // Read rendered text, retaining line breaks while excluding control labels.
    const read = node => {
      const clone = node.cloneNode(true);
      clone.querySelectorAll('button,.turn-action-controls,[data-markdown-copy=exclude],.result-thinking').forEach(n=>n.remove());
      clone.style.cssText='position:fixed;left:-100000px;pointer-events:none';
      document.body.append(clone);
      try { return clone.innerText.trim(); } finally { clone.remove(); }
    };
    let text = parts.map(read).join('\n\n');
    // New rendered text can be under a response-body container instead
    // of the legacy markdown selector. Read the actual visible subtree,
    // not a detached clone whose inherited CSS/print labels can differ.
    if (!text) {
      const bodies = [...state.querySelectorAll('[data-chatgpt-assistant-response] [data-response-body]')]
        .filter(n => n.getClientRects().length && getComputedStyle(n).visibility === 'visible'
          && !n.closest('[data-message-author-role=user],.result-thinking,[data-markdown-copy=exclude],[aria-hidden=true]')
          && (!user || (!user.contains(n) && (user.compareDocumentPosition(n) & 4))));
      // Only a unique response body inside the already-matched new turn.
      if (bodies.length === 1 && !bodies[0].querySelector('button,.turn-action-controls,[data-markdown-copy=exclude],.result-thinking'))
        text = bodies[0].innerText.trim();
    }
    if (!text && split) {
      const cleaned = read(state);
      const boundaries = [...cleaned.matchAll(marker)];
      if (boundaries.length === 1) text = cleaned.slice(boundaries[0].index + boundaries[0][0].length).trim();
    }
    if (changed && !pinned && (previous || !current))
      continue;
    results.push({key:root.dataset.turnKey,path,state:state.dataset.talvtTurnState,text,anchor:visibleAnchor});
  }
  if (differentConversation && results.length!==1)
    return JSON.stringify({error:'active conversation changed'});
  if (changed && !results.length)
    return JSON.stringify({keyed:true, transitioning:true, path});
  return JSON.stringify(results.length > 1 ? {error:'ambiguous new turns'} : results[0] || {keyed: roots.length > 0});
})"""


def probe(baseline, prompt, key, uuid=None, anchor=None):
    return PROBE + '(' + ','.join(json.dumps(x) for x in (baseline, prompt, key, selectors()["turn"], uuid, anchor)) + ')'
