"""render_widget: let the agent draw its own interactive visuals.

The agent writes a self-contained HTML/SVG/JS widget, this tool validates it
(services.widget_validator), injects the Haris bridge, and emits it to the
chat as an ``mcp_ui`` SSE event. The frontend renders it through McpAppFrame's
sandbox proxy with the strict CSP declared in WIDGET_CSP.

Invalid widgets are not shown; the errors go back to the model so it can fix
them and call the tool again.
"""

from __future__ import annotations

import functools
import json
import logging
import queue
import uuid

from models.sse_contract import UiBlock, encode_sse
from services.widget_validator import WIDGET_CSP, validate_widget_html

logger = logging.getLogger(__name__)

MAX_WIDGETS_PER_TURN = 3

# Injected into every widget. Maps host theme variables onto :root, keeps the
# frame height in sync with content, and exposes haris.sendPrompt(text) so a
# widget button can suggest a follow-up. The host accepts it only right after a
# user click and places it in the composer for the user to send. Speaks the
# MCP Apps JSON-RPC protocol the host (McpAppFrame) already implements.
WIDGET_BRIDGE = r"""<meta name="haris-theme" content="">
<style>
:root{--color-background-primary:#ffffff;--color-background-secondary:#f8f9fa;--color-text-primary:#3c4043;--color-text-secondary:#5f6368;--color-border-primary:#e8eaed;--font-sans:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;--border-radius-sm:8px;--border-radius-md:12px;--haris-chart-1:#378ADD;--haris-chart-2:#1D9E75;--haris-chart-3:#D85A30;--haris-chart-4:#7F77DD;--haris-chart-5:#BA7517;--haris-chart-6:#888780;--haris-good:#1D9E75;--haris-bad:#E24B4A;--haris-warn:#BA7517}
:root[data-theme=dark]{--color-background-primary:#292a2d;--color-background-secondary:#303134;--color-text-primary:#e8eaed;--color-text-secondary:#9aa0a6;--color-border-primary:#3c4043}
html,body{margin:0;padding:0;background:transparent;color:var(--color-text-primary);font-family:var(--font-sans);font-size:14px;line-height:1.5}
*,*::before,*::after{box-sizing:border-box}
body{overflow-wrap:break-word}
img,video,canvas,svg,select,input,button,textarea{max-width:100%}
img,video{height:auto}
</style>
<script>
(function(){
  var nextId=1,pending={},currentTheme=null;
  // Widgets often branch on prefers-color-scheme, which follows the OS, not the
  // Haris toggle. Answer it (CSS rules, media attributes, matchMedia) with the
  // Haris theme instead.
  function themeQuery(q,theme){return String(q).replace(/\(\s*prefers-color-scheme\s*:\s*(dark|light)\s*\)/gi,function(_,s){return s.toLowerCase()===theme?'(min-width:0px)':'(max-width:-1px)';});}
  var nativeMatch=window.matchMedia&&window.matchMedia.bind(window);
  if(nativeMatch){window.matchMedia=function(q){return nativeMatch(currentTheme&&/prefers-color-scheme/i.test(q)?themeQuery(q,currentTheme):q);};}
  function walkRules(rules,theme){Array.prototype.forEach.call(rules||[],function(rule){
    if(rule.media&&rule.cssRules){if(rule.__harisMedia==null)rule.__harisMedia=rule.media.mediaText;if(/prefers-color-scheme/i.test(rule.__harisMedia))rule.media.mediaText=themeQuery(rule.__harisMedia,theme);}
    if(rule.cssRules)walkRules(rule.cssRules,theme);
  });}
  function syncMedia(theme){
    Array.prototype.forEach.call(document.querySelectorAll('style[media],link[media]'),function(el){var orig=el.getAttribute('data-haris-media');if(orig==null){orig=el.getAttribute('media')||'';el.setAttribute('data-haris-media',orig);}if(/prefers-color-scheme/i.test(orig))el.setAttribute('media',themeQuery(orig,theme));});
    Array.prototype.forEach.call(document.styleSheets,function(sheet){var rules;try{rules=sheet.cssRules;}catch(e){return;}walkRules(rules,theme);});
  }
  function setTheme(theme){currentTheme=theme;var root=document.documentElement;root.setAttribute('data-theme',theme);root.style.colorScheme=theme;}
  var hint=document.querySelector('meta[name="haris-theme"]');
  var initialTheme=hint&&hint.getAttribute('content');
  if(initialTheme==='dark'||initialTheme==='light'){setTheme(initialTheme);}
  document.addEventListener('DOMContentLoaded',function(){if(currentTheme)syncMedia(currentTheme);});
  function send(m){window.parent.postMessage(m,'*');}
  function request(method,params){var id=nextId++;send({jsonrpc:'2.0',id:id,method:method,params:params||{}});return new Promise(function(r){pending[id]=r;});}
  function notify(method,params){send({jsonrpc:'2.0',method:method,params:params||{}});}
  window.addEventListener('message',function(e){
    if(e.source!==window.parent)return;
    var m=e.data;if(!m||typeof m!=='object')return;
    if(m.jsonrpc==='2.0'){
      if(m.id!=null&&!m.method&&pending[m.id]){pending[m.id](m.result||{});delete pending[m.id];}
      else if(m.method==='ui/notifications/host-context-changed'){applyContext(m.params);}
    }else if(m.type==='finelle-theme-change'){applyContext({theme:m.theme});}
  });
  function applyContext(ctx){
    if(!ctx)return;
    var root=document.documentElement;
    var theme=ctx.theme==='dark'||ctx.theme==='light'?ctx.theme:root.getAttribute('data-theme')||'light';
    if(root.getAttribute('data-theme')!==theme){
      ['--color-background-primary','--color-background-secondary','--color-text-primary','--color-text-secondary','--color-border-primary'].forEach(function(k){root.style.removeProperty(k);});
    }
    setTheme(theme);syncMedia(theme);
    var vars=(ctx.styles&&ctx.styles.variables)||{};
    Object.keys(vars).forEach(function(k){root.style.setProperty(k,vars[k]);});
    document.dispatchEvent(new CustomEvent('haris:theme',{detail:{theme:theme}}));
  }
  // Measure body too: widgets that set html/body height:100% or body overflow:auto
  // keep documentElement at the frame height and would otherwise scroll inside.
  var lastHeight=0,sizeQueued=false;
  function reportSize(){var d=document.documentElement,b=document.body;var h=Math.ceil(Math.max(d.scrollHeight,b?b.scrollHeight:0));if(h>0&&h!==lastHeight){lastHeight=h;notify('ui/notifications/size-changed',{height:h});}}
  function queueSize(){if(sizeQueued)return;sizeQueued=true;(window.requestAnimationFrame||setTimeout)(function(){sizeQueued=false;reportSize();});}
  window.haris={
    sendPrompt:function(text){if(typeof text==='string'&&text.trim()){notify('ui/message',{role:'user',content:{type:'text',text:text.trim()}});}},
    theme:function(){return document.documentElement.getAttribute('data-theme')||'light';}
  };
  request('ui/initialize',{appInfo:{name:'haris-widget',version:'1.0.0'},appCapabilities:{},protocolVersion:'2026-01-26'}).then(function(res){applyContext(res.hostContext);notify('ui/notifications/initialized');reportSize();});
  window.addEventListener('load',reportSize);
  if(window.ResizeObserver){var ro=new ResizeObserver(queueSize);ro.observe(document.documentElement);document.addEventListener('DOMContentLoaded',function(){if(document.body)ro.observe(document.body);});}
  if(window.MutationObserver){document.addEventListener('DOMContentLoaded',function(){if(document.body)new MutationObserver(queueSize).observe(document.body,{childList:true,subtree:true,attributes:true,characterData:true});});}
})();
</script>"""


def _inject_bridge(widget_html: str) -> str:
    """Place the bridge at the start of <head> (or the document) so its theme
    variables exist before the widget's own styles and scripts run."""
    lowered = widget_html.lower()
    head_at = lowered.find("<head")
    if head_at != -1:
        close = widget_html.find(">", head_at)
        if close != -1:
            return widget_html[: close + 1] + WIDGET_BRIDGE + widget_html[close + 1 :]
    return WIDGET_BRIDGE + widget_html


def render_widget(title: str, widget_html: str, description: str = "") -> str:
    """Render an interactive visual (chart, diagram, calculator, dashboard) in the chat.

    Load the `widget-design` skill BEFORE your first call: it defines the
    rendering contract (theme variables, allowed libraries, size limits,
    FinOps conventions). Get the numbers from your cost tools first, then
    embed them as data in the widget; the widget cannot call APIs.

    Use it only when the current user request asks for a visual, or the current
    data answer is materially clearer as a trend, breakdown, comparison, what-if
    calculator, architecture or process diagram. Prefer existing chart tools
    for standard charts they already produce. Do not generate a widget for a
    conceptual or documentation answer, or continue a prior turn's widget
    request unless the current user explicitly refers to that visualization.

    Args:
        title: Short sentence-case name for the widget, e.g. "Compute spend vs budget".
        widget_html: Complete, self-contained HTML (inline CSS and JS, or SVG).
            Scripts may load only from cdn.jsdelivr.net, cdnjs.cloudflare.com
            or unpkg.com. No network calls, storage, forms, or nested frames.
        description: Optional one-sentence summary of what the widget shows,
            used for accessibility.

    Returns:
        JSON. On success {"rendered": true, ...}: the user already sees the
        widget, so do not repeat its content or paste the HTML in your reply;
        add only the insight around it. On failure {"rendered": false,
        "errors": [...]}: fix every listed problem and call render_widget again.
    """
    # Placeholder body: the per-request version is built by make_render_widget,
    # which has the SSE queue. Kept callable for imports and schema generation.
    return json.dumps({"rendered": False, "errors": ["render_widget is not available in this context."]})


def make_render_widget(event_q: queue.Queue, request_state: dict | None = None):
    """Build the per-request render_widget tool bound to this request's SSE queue."""

    @functools.wraps(render_widget)
    def _render_widget(title: str, widget_html: str, description: str = "") -> str:
        state = request_state if request_state is not None else {}
        count = int(state.get("widget_count", 0))
        if count >= MAX_WIDGETS_PER_TURN:
            return json.dumps({
                "rendered": False,
                "errors": [f"At most {MAX_WIDGETS_PER_TURN} widgets per answer. Combine views into one widget."],
            })

        errors = validate_widget_html(widget_html)
        clean_title = (title or "").strip()[:120]
        if not clean_title:
            errors.insert(0, "Provide a short title.")
        if errors:
            logger.info("render_widget rejected (%d problems): %s", len(errors), errors[:3])
            return json.dumps({
                "rendered": False,
                "errors": errors,
                "hint": "Fix every problem listed, then call render_widget again with the full corrected HTML.",
            })

        widget_id = uuid.uuid4().hex[:12]
        event = UiBlock(content=json.dumps({
            "type": "mcp_ui",
            "resourceUri": f"ui://haris-widgets/{widget_id}",
            "chartUrl": f"widget://{widget_id}",
            "toolName": "render_widget",
            "html": _inject_bridge(widget_html),
            "meta": {
                "csp": WIDGET_CSP,
                "title": clean_title,
                **({"description": description.strip()[:300]} if description and description.strip() else {}),
            },
        }))
        event_q.put(encode_sse(event))
        state["widget_count"] = count + 1
        state["had_mcp_ui"] = True
        logger.info("render_widget emitted %s (%s, %d chars)", widget_id, clean_title, len(widget_html))
        return json.dumps({
            "rendered": True,
            "widget_id": widget_id,
            "note": "The user can see the widget now. Do not repeat its contents or include the HTML in your reply.",
        })

    return _render_widget
