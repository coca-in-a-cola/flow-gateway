"""Bounded, prompt-free browser probes for one composer attempt."""

import json

from .flow_driver import COMPOSER_SELECTOR, COMPOSER_TAG, IMAGE_TILE_SELECTOR


def focus_js() -> str:
    return """(() => { /* composerFocusProbe */
      const e = document.querySelector(%s);
      if (!e) return {present:false, focused:false, events:[]};
      e.scrollIntoView({block:'center', inline:'center'});
      const r = e.getBoundingClientRect(), x = r.x+r.width/2, y = r.y+r.height/2;
      const hit = document.elementFromPoint(x,y), s = getComputedStyle(e);
      const events = [];
      const names = ['pointerdown','mousedown','focus','focusin'];
      const handler = ev => { if (ev.target === e || e.contains(ev.target)) events.push(ev.type); };
      names.forEach(n => document.addEventListener(n,handler,true));
      const alreadyFocused = document.activeElement === e || e.contains(document.activeElement);
      if (!alreadyFocused) e.focus({preventScroll:true});
      names.forEach(n => document.removeEventListener(n,handler,true));
      return {present:true,x,y,hit_editor:!!hit && (hit===e || e.contains(hit)),
        visible:r.width>0 && r.height>0 && s.visibility==='visible' && s.display!=='none',
        editable:e.isContentEditable, already_focused:alreadyFocused, focused:document.activeElement===e || e.contains(document.activeElement),
        empty:!(e.innerText || e.textContent || '').trim(),events};
    })()""" % json.dumps(COMPOSER_SELECTOR)


def insertion_js(prompt: str) -> str:
    return """(() => { /* composerInsertionExact */
      const e=document.querySelector(%s);
      return !!e && document.activeElement===e && !!(e.innerText || e.textContent || '').trim()
        && (e.innerText || e.textContent || '') === %s;
    })()""" % (json.dumps(COMPOSER_SELECTOR), json.dumps(prompt))


def page_state_js() -> str:
    return """(() => { /* composerPageState */
      const scope=document.querySelector(%s);
      const b=scope && [...scope.querySelectorAll('button')].find(x => {
        const i=x.querySelector('mat-icon'); return i && i.textContent.trim()==='arrow_forward'; });
      const text=(document.body && document.body.innerText || '').toLowerCase();
      return {submit_present:!!b, submit_disabled:!!b && (b.disabled || b.getAttribute('aria-disabled')==='true'),
        queue:text.includes('queue'), limit:text.includes('limit'), error:text.includes('error'),
        tile_count:document.querySelectorAll(%s).length};
    })()""" % (json.dumps(COMPOSER_TAG), json.dumps(IMAGE_TILE_SELECTOR))
