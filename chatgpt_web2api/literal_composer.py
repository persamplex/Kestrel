"""Literal JSON draft insertion through the existing browser editor.

No fetch interception, network rewriting, clipboard writes, or second send.
Only an empty, unique editable composer is eligible. The installed helper
retains its draft, attachment, and send-button verification.
"""
import os

FENCE = chr(96)*3
FENCE_BYTES = 8


def enabled():
    return os.getenv("KESTREL_LITERAL_COMPOSER","1")=="1"


MAX_FENCE_LENGTH = 256
MAX_BOUNDARY_WHITESPACE = 16


def match_post(expected,actual,parts):
    """Match exact payload or one symmetric backtick fence.

    Only boundary whitespace and the fence length may vary. Never normalize,
    repair, or semantically compare JSON contents.
    """
    if not isinstance(expected,str) or not isinstance(actual,str):
        return None
    if not isinstance(parts,list) or len(parts)!=1 or not isinstance(parts[0],str) or parts[0]!=actual:
        return None
    if actual==expected:
        return "raw_exact"
    if actual==FENCE+"\n"+expected+"\n"+FENCE:
        return "code_fence_exact"
    if not expected.startswith("{"):
        return None
    extra=len(actual)-len(expected)
    if not FENCE_BYTES<=extra<=2*MAX_FENCE_LENGTH+2+MAX_BOUNDARY_WHITESPACE:
        return None
    import re
    # Match the bounded wrapper, then compare the payload itself verbatim.
    # An opening run longer than three is normal for embedded backticks.
    pattern=r"[ \t\r\n]{0,16}("+chr(96)+r"{3,256})[ \t]{0,16}\r?\n[ \t\r\n]{0,16}"
    m=re.match(pattern,actual[:MAX_FENCE_LENGTH+MAX_BOUNDARY_WHITESPACE+2])
    if not m:
        return None
    fence=m.group(1)
    start=m.end()
    suffix=actual[start+len(expected):]
    if actual[start:start+len(expected)]!=expected:
        return None
    if not re.fullmatch(r"[ \t\r\n]{0,16}\r?\n"+re.escape(fence)+r"[ \t\r\n]{0,16}",suffix):
        return None
    whitespace=extra-(2*len(fence)+2)
    if not 0<=whitespace<=MAX_BOUNDARY_WHITESPACE:
        return None
    if len(fence)==3:
        return "code_fence_whitespace_exact"
    return "code_fence_variable_exact" if whitespace==0 else "code_fence_variable_whitespace_exact"


def post_diagnostics(expected,actual):
    """Fixed metadata only; never log caller text or boundary characters."""
    if not isinstance(expected,str) or not isinstance(actual,str):
        return {}
    wrapped=FENCE+"\n"+expected+"\n"+FENCE
    pos=actual.find(expected)
    out={"literal_expected_chars":len(expected),"literal_wrapper_delta":len(actual)-len(wrapped),
         "literal_inner_exact":pos>=0}
    if pos>=0:
        prefix=actual[:pos];suffix=actual[pos+len(expected):]
        allowed=FENCE+" \t\r\n"
        out.update(literal_prefix_chars=len(prefix),literal_suffix_chars=len(suffix),
                   literal_boundary_fence_whitespace=all(c in allowed for c in prefix+suffix),
                   literal_open_backticks=prefix.count(chr(96)),
                   literal_close_backticks=suffix.count(chr(96)),
                   literal_boundary_cr_count=prefix.count("\r")+suffix.count("\r"),
                   literal_boundary_lf_count=prefix.count("\n")+suffix.count("\n"),
                   literal_boundary_space_count=prefix.count(" ")+suffix.count(" "),
                   literal_boundary_tab_count=prefix.count("\t")+suffix.count("\t"))
    else:
        out["literal_first_difference"]=next((i for i,(a,b) in enumerate(zip(wrapped,actual)) if a!=b),min(len(wrapped),len(actual)))
    return out


def wrap_expression(expected_arg,limit,send_expression,*,defer_disabled=False):
    # All text stays inside textContent, never parsed as caller HTML.
    # This is an ordinary editor paste operation, not a network mutation.
    js=r"""(async(expected)=>{
const start=performance.now(),origin=performance.timeOrigin,path=location.href;
const diag={literalPhase:'initial',literalPastePrevented:false,literalInsertAccepted:false};
const fail=(code)=>({status:'failed',success:false,sent:false,code,literalComposer:true,literalDraftVerified:false,...diag});
const samePage=()=>location.origin==='https://chatgpt.com'&&performance.timeOrigin===origin&&location.href===path;
const sel='[contenteditable=true][role=textbox],textarea#prompt-textarea,#prompt-textarea';
const editors=()=>[...document.querySelectorAll(sel)].filter(e=>e.getClientRects().length&&getComputedStyle(e).visibility==='visible'&&!e.closest('[inert]'));
const empty=e=>!String(e.innerText||'').trim()&&!String(e.textContent||'').trim()&&!String(e.value||'').trim();
const ready=()=>samePage()&&document.hasFocus()&&typeof window.sendMessage==='function'&&
 !document.querySelector('[data-testid=stop-button],#challenge-form,#cf-challenge-running')&&
 (typeof window.isSendBusy!=='function'||!window.isSendBusy())&&
 (typeof window.CGPT?.status!=='function'||window.CGPT.status()?.busy!==true);
if(!ready())return fail('LITERAL_COMPOSER_NOT_READY');
const es=editors(),e=es[0];
if(es.length===0)return fail('LITERAL_COMPOSER_EDITOR_MISSING');
if(es.length!==1)return fail('LITERAL_COMPOSER_MULTIPLE_EDITORS');
if(!e.isContentEditable||e.matches(':disabled,[readonly],[aria-disabled=true]'))
 return fail('LITERAL_COMPOSER_EDITOR_UNSUPPORTED');
if(!empty(e))return fail('LITERAL_COMPOSER_DRAFT_EXISTS');
if(e.querySelector('img,video,a,button,[contenteditable=false]')||
 e.closest('form')?.querySelector('[data-testid*="attachment"],[data-testid*="file-preview"]')||
 [...document.querySelectorAll('input[type=file]')].some(x=>x.files?.length))
 return fail('LITERAL_COMPOSER_ATTACHMENT');
let interrupted=false;
const events=['keydown','pointerdown','paste','drop','compositionstart'];
const interaction=ev=>{if(ev.isTrusted)interrupted=true;};
for(const name of events)document.addEventListener(name,interaction,true);
const sameEditor=()=>!interrupted&&ready()&&editors().length===1&&editors()[0]===e;
const literal=(text)=>sameEditor()&&e.children.length===1&&e.firstElementChild?.matches('pre')&&
 e.querySelectorAll('pre>code').length===1&&e.querySelector('pre>code')?.textContent===text&&
 e.textContent===text&&e.innerText.trim()===text;
const valid=()=>literal(expected);
const waitLiteral=async(text,ms)=>{
 const deadline=Math.min(start+LIMIT-1500,performance.now()+ms);
 while(!literal(text)&&!interrupted&&samePage()&&performance.now()<deadline)
  await new Promise(resolve=>setTimeout(resolve,25));
 return literal(text);
};
const snapshot=()=>{
 const ed=editors();
 diag.literalEditorCount=ed.length;
 diag.literalSameEditor=ed.length===1&&ed[0]===e;
 diag.literalCodePresent=!!e.querySelector('pre>code');
 diag.literalTextChars=e.textContent?.length||0;
 diag.literalTextExact=e.textContent===expected;
 diag.literalVisible=document.visibilityState==='visible';
 diag.literalFocused=document.hasFocus();
};
try{
 if(!samePage()||interrupted)return fail('LITERAL_COMPOSER_NOT_READY');
 if(!empty(e))return fail('LITERAL_COMPOSER_DRAFT_EXISTS');
 // Only paste a one-character seed. The live editor may discard code
 // block formatting on large HTML paste. Insert the remaining text using
 // the browser's normal editing transaction inside the verified code node.
 // A JSON protocol always starts with "{". No arbitrary text fallback.
 if(!expected.startsWith('{')||expected.includes('\n')||expected.includes('\r'))
  return fail('LITERAL_COMPOSER_PROTOCOL_INVALID');
 const seed=expected.slice(0,1);
 const pre=document.createElement('pre'),code=document.createElement('code');
 code.textContent=seed;pre.append(code);
 e.focus();
 if(document.activeElement!==e||!sameEditor()||!empty(e))
  return fail('LITERAL_COMPOSER_NOT_READY');
 const dt=new DataTransfer();
 dt.setData('text/plain',seed);dt.setData('text/html',pre.outerHTML);
 diag.literalPhase='seed';
 const pasteStart=performance.now();
 const ev=new ClipboardEvent('paste',{clipboardData:dt,bubbles:true,cancelable:true});
 e.dispatchEvent(ev);
 diag.literalPastePrevented=ev.defaultPrevented===true;
 diag.literalPasteMs=performance.now()-pasteStart;
 if(!await waitLiteral(seed,2500)){snapshot();return fail('LITERAL_COMPOSER_SEED_MISMATCH');}
 diag.literalPhase='insert';
 const node=e.querySelector('pre>code');
 if(!node||!literal(seed)||document.activeElement!==e){snapshot();return fail('LITERAL_COMPOSER_SEED_MISMATCH');}
 const range=document.createRange();range.selectNodeContents(node);range.collapse(false);
 const selection=window.getSelection();
 if(!selection){snapshot();return fail('LITERAL_COMPOSER_SELECTION_FAILED');}
 selection.removeAllRanges();selection.addRange(range);
 if(selection.rangeCount!==1||!node.contains(selection.anchorNode)||!selection.isCollapsed||
    document.activeElement!==e||!literal(seed)){
  snapshot();return fail('LITERAL_COMPOSER_SELECTION_FAILED');
 }
 const insertStart=performance.now();
 diag.literalInsertAccepted=document.execCommand('insertText',false,expected.slice(1))===true;
 diag.literalInsertMs=performance.now()-insertStart;
 if(!await waitLiteral(expected,Math.min(8000,Math.max(2500,expected.length/20)))) {
  snapshot();return fail('LITERAL_COMPOSER_DRAFT_MISMATCH');
 }
 snapshot();
 diag.literalPhase='helper_verify';
 const draftLimit=Math.min(8000,Math.floor(LIMIT-(performance.now()-start)-1000));
 if(draftLimit<500)return fail('LITERAL_COMPOSER_NOT_READY');
 const check=await window.sendMessage(expected,{send:false,timeout:draftLimit,replaceDraft:false});
 if(check?.success!==true||check?.verified!==true||check?.status!=='draft_ready'||check?.sent!==false)
  return {...fail('LITERAL_COMPOSER_DRAFT_UNVERIFIED'),sent:check?.sent===false?false:null};
 if(!valid()){snapshot();return fail('LITERAL_COMPOSER_DRAFT_MISMATCH');}
 diag.literalPhase='send';
 const guardRemaining=Math.floor(LIMIT-(performance.now()-start));
 if(guardRemaining<1000)return fail('LITERAL_COMPOSER_NOT_READY');
 // Same synchronous handoff to the helper's sole real send. The helper
 // independently checks draft, attachments and button before clicking.
 const draftMs=performance.now()-start;
 if(DEFER_DISABLED&&(DISABLED_BUTTON)){
  // No real send has occurred. The owned driver may hover this disabled
  // control and resume only the same verified draft if no limit is found.
  return {status:'draft_ready',success:true,sent:false,verified:true,...diag,
   literalDeferred:true,literalDocument:origin,literalPath:path,
   literalComposer:true,literalDraftVerified:true,inputGuardDraftMs:draftMs};
 }
 const result=await (SEND_EXPRESSION);
 return {...result,...diag,literalComposer:true,literalDraftVerified:true,inputGuardDraftMs:draftMs};
}finally{for(const name of events)document.removeEventListener(name,interaction,true);}
})(EXPECTED_ARG)"""
    # Substitute only template markers, never rescan inserted caller data.
    import re
    from .send_limit import BUTTON
    return re.sub(r"LIMIT|SEND_EXPRESSION|EXPECTED_ARG|DEFER_DISABLED|DISABLED_BUTTON",
                  lambda m:{"LIMIT":str(limit),"SEND_EXPRESSION":send_expression,
                            "EXPECTED_ARG":expected_arg,"DEFER_DISABLED":"true" if defer_disabled else "false",
                            "DISABLED_BUTTON":BUTTON}[m.group()],js)


def resume_expression(expected,document,path,remaining_ms):
    """Resume a deferred *unsent* literal draft after a read-only hover."""
    import json
    js=r"""(async(expected,doc,path,limit)=>{
const reject=()=>({status:'failed',success:false,sent:false,code:'LITERAL_COMPOSER_DRAFT_MISMATCH',literalComposer:true,literalDraftVerified:false});
const es=[...document.querySelectorAll('[contenteditable=true][role=textbox],textarea#prompt-textarea,#prompt-textarea')].filter(e=>e.getClientRects().length&&getComputedStyle(e).visibility==='visible'&&!e.closest('[inert]'));
const e=es[0],f=e?.closest('form');
if(location.origin!=='https://chatgpt.com'||location.href!==path||performance.timeOrigin!==doc||
 !document.hasFocus()||es.length!==1||!e.isContentEditable||!f||e.matches(':disabled,[readonly],[aria-disabled=true]')||
 e.children.length!==1||!e.firstElementChild?.matches('pre')||
 e.querySelectorAll('pre>code').length!==1||e.querySelector('pre>code')?.textContent!==expected||
 e.textContent!==expected||e.innerText.trim()!==expected||
 e.querySelector('img,video,a,button,[contenteditable=false]')||
 f.querySelector('[data-testid*="attachment"],[data-testid*="file-preview"]')||
 [...document.querySelectorAll('input[type=file]')].some(x=>x.files?.length)||
 document.querySelector('[data-testid=stop-button],#challenge-form,#cf-challenge-running')||
 typeof window.sendMessage!=='function'||(typeof window.isSendBusy==='function'&&window.isSendBusy())||
 (typeof window.CGPT?.status==='function'&&window.CGPT.status()?.busy===true))return reject();
const result=await window.sendMessage(expected,{send:true,timeout:limit,replaceDraft:false});
return {...result,literalComposer:true,literalDraftVerified:true,literalResumed:true};
})(ARGS)"""
    return js.replace("ARGS",",".join(json.dumps(v,ensure_ascii=True) for v in (expected,document,path,remaining_ms)),1)
