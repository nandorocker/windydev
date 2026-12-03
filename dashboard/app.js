const list = document.querySelector('#previews');
const status = document.querySelector('#status');
let last = '';

async function refresh() {
  try {
    const response = await fetch('/api/previews');
    if (!response.ok) throw new Error('Catalog unavailable');
    const rows = await response.json();
    const snapshot = JSON.stringify(rows);
    status.textContent = rows.length === 0 ? 'No previews running. Start a dev server on this machine.'
      : `${rows.length} ${rows.length === 1 ? 'preview' : 'previews'} running`;
    if (snapshot === last) return;
    const activeURL = list.contains(document.activeElement) ? document.activeElement.href : null;
    list.replaceChildren(...rows.map(row => {
      const item = document.createElement('li');
      const labels = document.createElement('div');
      const name = document.createElement('strong');
      const detail = document.createElement('small');
      name.textContent = row.project;
      detail.textContent = row.branch ? `${row.branch} · :${row.port}` : `:${row.port}`;
      labels.append(name, detail);
      const link = document.createElement('a');
      link.href = row.url;
      link.textContent = 'Open preview';
      link.setAttribute('aria-label', `Open ${row.project} on port ${row.port}`);
      item.append(labels, link);
      return item;
    }));
    if (activeURL) Array.from(list.querySelectorAll('a')).find(link => link.href === activeURL)?.focus();
    last = snapshot;
  } catch {
    status.textContent = 'Could not refresh previews. Retrying…';
  }
}

async function poll() {
  await refresh();
  setTimeout(poll, 5000);
}
poll();
