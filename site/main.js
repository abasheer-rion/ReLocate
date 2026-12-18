document.documentElement.classList.add('js');
document.addEventListener('DOMContentLoaded', function () {
  var reduce = matchMedia('(prefers-reduced-motion: reduce)').matches;

  // Reveal on scroll
  var items = document.querySelectorAll('.reveal, .chartbox, .timeline');
  if ('IntersectionObserver' in window && !reduce) {
    var io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) { if (e.isIntersecting) { e.target.classList.add('in'); io.unobserve(e.target); } });
    }, { threshold: 0.15, rootMargin: '0px 0px -6% 0px' });
    items.forEach(function (el) { io.observe(el); });
  } else {
    items.forEach(function (el) { el.classList.add('in'); });
  }

  // Tabs
  document.querySelectorAll('[data-tabs]').forEach(function (box) {
    var tabs = box.querySelectorAll('[role=tab]');
    var panels = box.querySelectorAll('[role=tabpanel]');
    function pick(i) {
      tabs.forEach(function (t, n) { t.setAttribute('aria-selected', n === i ? 'true' : 'false'); t.tabIndex = n === i ? 0 : -1; });
      panels.forEach(function (p, n) { p.hidden = n !== i; });
    }
    tabs.forEach(function (t, i) {
      t.addEventListener('click', function () { pick(i); });
      t.addEventListener('keydown', function (e) {
        var k = e.key === 'ArrowDown' || e.key === 'ArrowRight' ? 1 : e.key === 'ArrowUp' || e.key === 'ArrowLeft' ? -1 : 0;
        if (k) { e.preventDefault(); var n = (i + k + tabs.length) % tabs.length; pick(n); tabs[n].focus(); }
      });
    });
    pick(0);
  });

  // Copy buttons
  document.querySelectorAll('pre[data-copy]').forEach(function (pre) {
    var b = document.createElement('button');
    b.className = 'copy'; b.type = 'button'; b.textContent = 'Copy';
    b.addEventListener('click', function () {
      var text = pre.innerText.replace(/\nCopy$/, '').replace(/^Copy\n/, '');
      (navigator.clipboard ? navigator.clipboard.writeText(text) : Promise.reject()).then(function () {
        b.textContent = 'Copied'; setTimeout(function () { b.textContent = 'Copy'; }, 1600);
      }, function () { b.textContent = 'Press Ctrl+C'; });
    });
    pre.appendChild(b);
  });

  // Mobile menu
  var m = document.querySelector('.menu'), nav = document.querySelector('nav.main');
  if (m && nav) m.addEventListener('click', function () {
    var open = nav.classList.toggle('open'); m.setAttribute('aria-expanded', open ? 'true' : 'false');
  });
});
