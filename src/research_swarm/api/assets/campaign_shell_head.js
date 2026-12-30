
(() => {
  const themes = ['pop', 'mono', 'night', 'ink'];
  const picker = document.querySelector('#swarm-theme');
  function apply(theme) {
    if (!themes.includes(theme)) return;
    document.body.classList.remove(...themes.map(name => 'overprint-' + name));
    document.body.classList.add('overprint-' + theme);
    if (picker) picker.value = theme;
    document.dispatchEvent(new Event('swarm-theme-change'));
    // A live shell may hold a visible report and its preloading replacement.
    document.querySelectorAll('iframe').forEach(frame => {
      if (frame.contentWindow) frame.contentWindow.postMessage({type: 'swarm-theme', theme}, '*');
    });
  }
  if (picker) picker.addEventListener('change', () => apply(picker.value));
  window.addEventListener('message', event => {
    if (parent !== window && event.source === parent && event.data?.type === 'swarm-theme') {
      apply(event.data.theme);
    }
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
