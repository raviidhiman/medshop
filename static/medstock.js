/* MedStock Pro — shared interactions (no inline scripts, works under a strict CSP). */
(function () {
  'use strict';

  // ── Sidebar (mobile) ───────────────────────────────────────────────────────
  var sidebar = document.getElementById('sidebar');
  var overlay = document.getElementById('overlay');

  function openSidebar() {
    if (!sidebar) return;
    sidebar.classList.add('open');
    if (overlay) overlay.classList.add('active');
    document.body.style.overflow = 'hidden';
  }
  function closeSidebar() {
    if (!sidebar) return;
    sidebar.classList.remove('open');
    if (overlay) overlay.classList.remove('active');
    document.body.style.overflow = '';
  }
  document.querySelectorAll('[data-sidebar-open]').forEach(function (el) {
    el.addEventListener('click', openSidebar);
  });
  document.querySelectorAll('[data-sidebar-close]').forEach(function (el) {
    el.addEventListener('click', closeSidebar);
  });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape') closeSidebar();
  });

  // ── Confirmation prompts on destructive forms ──────────────────────────────
  document.querySelectorAll('form[data-confirm]').forEach(function (form) {
    form.addEventListener('submit', function (e) {
      if (!window.confirm(form.getAttribute('data-confirm'))) e.preventDefault();
    });
  });

  // ── Live search on the inventory page ──────────────────────────────────────
  var box = document.getElementById('live-search-box');
  var input = document.getElementById('live-search');
  var results = document.getElementById('search-results');
  if (!box || !input || !results) return;

  var searchUrl = box.getAttribute('data-search-url') || '/api/search';
  var editBase = box.getAttribute('data-edit-base') || '/medicines/edit/';
  var listUrl = box.getAttribute('data-list-url') || '/medicines';
  var timer;

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function pill(cls, label) {
    return '<span class="pill ' + cls + '">' + label + '</span>';
  }
  function hide() {
    results.hidden = true;
    results.style.display = 'none';
    results.innerHTML = '';
  }

  function render(items, query) {
    var list = items.map(function (m) {
      var meta = [m.manufacturer, m.category].filter(Boolean).map(esc).join(' · ');
      var status = m.is_expired ? pill('pill-expired', 'Expired')
        : m.is_low ? pill('pill-low', 'Low stock')
        : pill('pill-ok', 'In stock');
      var href = editBase + encodeURIComponent(m.id);
      return '' +
        '<div class="search-result-item" role="option" tabindex="0" data-href="' + esc(href) + '">' +
          '<div class="search-result-main">' +
            '<div class="search-result-name">' + esc(m.name) + '</div>' +
            '<div class="search-result-meta">' + (meta || '&nbsp;') + '</div>' +
          '</div>' +
          '<div class="search-result-side">' +
            '<span class="price">₹' + Number(m.price).toFixed(2) + '</span>' +
            status +
          '</div>' +
        '</div>';
    }).join('');
    var seeAllHref = listUrl + '?search=' + encodeURIComponent(query);
    results.innerHTML = list +
      '<div class="search-result-item search-result-all" role="option" tabindex="0" data-href="' + esc(seeAllHref) + '">' +
        '<span class="search-result-meta">See all results for “' + esc(query) + '”</span>' +
      '</div>';
    results.hidden = false;
    results.style.display = 'block';
  }

  results.addEventListener('click', function (e) {
    var row = e.target.closest('[data-href]');
    if (row) window.location = row.getAttribute('data-href');
  });
  results.addEventListener('keydown', function (e) {
    if (e.key === 'Enter' || e.key === ' ') {
      var row = e.target.closest('[data-href]');
      if (row) {
        e.preventDefault();
        window.location = row.getAttribute('data-href');
      }
    }
  });

  input.addEventListener('input', function () {
    clearTimeout(timer);
    var q = input.value.trim();
    if (!q) { hide(); return; }
    timer = setTimeout(function () {
      fetch(searchUrl + '?q=' + encodeURIComponent(q), {
        headers: { 'Accept': 'application/json' },
        credentials: 'same-origin'
      }).then(function (res) {
        if (!res.ok) { hide(); return null; }
        return res.json();
      }).then(function (data) {
        if (!data) return;
        if (input.value.trim() !== q) return;
        if (!Array.isArray(data) || !data.length) {
          results.innerHTML = '<div class="search-result-empty">No medicines match “' + esc(q) + '”.</div>';
          results.hidden = false;
          results.style.display = 'block';
          return;
        }
        render(data, q);
      }).catch(function () { hide(); });
    }, 240);
  });

  document.addEventListener('click', function (e) {
    if (!box.contains(e.target)) hide();
  });

  input.addEventListener('keydown', function (e) {
    if (e.key === 'Enter') {
      e.preventDefault();
      var q = input.value.trim();
      window.location = q ? listUrl + '?search=' + encodeURIComponent(q) : listUrl;
    }
    if (e.key === 'Escape') hide();
  });
})();
