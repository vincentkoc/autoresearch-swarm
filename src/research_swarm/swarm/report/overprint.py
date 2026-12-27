"""Pinned Overprint native CSS and fonts, embedded for offline report portability."""

import base64
from importlib.resources import files


def _stylesheet() -> str:
    assets = files("research_swarm.swarm.report").joinpath("_overprint")
    css = assets.joinpath("overprint.css").read_text(encoding="utf-8")
    for name in ("geist", "geist-mono"):
        encoded = base64.b64encode(assets.joinpath(f"{name}.woff2").read_bytes()).decode("ascii")
        css = css.replace(f"url(./{name}.woff2)", f"url(data:font/woff2;base64,{encoded})")
    return css


STYLE = _stylesheet()
BRIDGE_STYLE = (
    files("research_swarm.swarm.report").joinpath("overprint.css").read_text(encoding="utf-8")
)
WORKBENCH_STYLE = (
    files("research_swarm.swarm.report").joinpath("workbench.css").read_text(encoding="utf-8")
)
BODY = '<body class="op overprint-pop" data-density="compact">'
THEME_CONTROL = (
    '<label class="swarm-theme op-meta" for="swarm-theme">Theme '
    '<select id="swarm-theme" class="op-input">'
    '<option value="pop">Pop</option><option value="mono">Mono</option>'
    '<option value="night">Night</option><option value="ink">Ink</option>'
    "</select></label>"
)


def more_menu(controls: str) -> str:
    """Wrap secondary header actions: inline on wide screens, one overflow menu on narrow."""
    return (
        "<details class=wb-more open><summary class=op-button aria-label='More actions'>"
        f"More</summary><div class=wb-more-menu>{controls}</div></details>"
    )


SCRIPT = """
(() => {
  const themes = ['pop', 'mono', 'night', 'ink'];
  const picker = document.querySelector('#swarm-theme');
  function apply(theme) {
    if (!themes.includes(theme)) return;
    document.body.classList.remove(...themes.map(name => 'overprint-' + name));
    document.body.classList.add('overprint-' + theme);
    if (picker) picker.value = theme;
    document.dispatchEvent(new Event('swarm-theme-change'));
    const frame = document.querySelector('iframe');
    if (frame && frame.contentWindow) {
      frame.contentWindow.postMessage({type: 'swarm-theme', theme}, '*');
    }
  }
  if (picker) picker.addEventListener('change', () => apply(picker.value));
  window.addEventListener('message', event => {
    if (parent !== window && event.source === parent && event.data?.type === 'swarm-theme') {
      apply(event.data.theme);
    }
  });
  document.addEventListener('swarm-frame-ready', () => {
    if (picker) apply(picker.value);
  });
  // Secondary header actions sit inline on wide screens and fold into one menu on narrow.
  const menus = [...document.querySelectorAll('details.wb-more')];
  if (menus.length) {
    const narrow = matchMedia('(max-width: 760px)');
    const sync = () => menus.forEach(menu => { menu.open = !narrow.matches; });
    narrow.addEventListener('change', sync);
    sync();
    document.addEventListener('click', event => {
      if (!narrow.matches) return;
      menus.forEach(menu => {
        if (menu.open && !menu.contains(event.target)) menu.open = false;
      });
    });
  }
})();
"""
