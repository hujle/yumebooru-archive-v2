document.addEventListener('DOMContentLoaded', function () {
    const search = document.getElementById('fangame_search');
    const hidden = document.getElementById('fangame_id');
    if (!search || !hidden) return;
    function resolveHiddenId() {
      hidden.value = '';
      const val = search.value.trim().toLowerCase();
      if (!val) return;
      const options = [...document.querySelectorAll('#games-list option')];
      const selected = options.find(function (opt) {
        return (opt.value || '').toLowerCase() === val;
      });
      if (selected) {
        hidden.value = selected.getAttribute('data-id') || '';
        return;
      }
      const matches = options.filter(function (opt) {
        const title = (opt.getAttribute('data-title') || '').toLowerCase();
        const alt = (opt.textContent || '').toLowerCase();
        return title === val || alt.split(',').map(function (s) { return s.trim(); }).includes(val);
      });
      if (matches.length === 1) hidden.value = matches[0].getAttribute('data-id') || '';
    }
    search.addEventListener('input', resolveHiddenId);
    search.addEventListener('change', resolveHiddenId);
    // Pre-fill hidden id if search value matches a game title exactly on load.
    resolveHiddenId();
  });
