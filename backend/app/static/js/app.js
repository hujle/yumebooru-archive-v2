function updateToggleIcon(theme) {
  const btn = document.getElementById('theme-toggle');
  if (!btn) return;
  const icon = btn.querySelector('i');
  if (icon) icon.className = `fas fa-${theme === 'dark' ? 'moon' : 'sun'}`;
  btn.setAttribute('title', theme === 'dark' ? 'Switch to light theme' : 'Switch to dark theme');
  btn.setAttribute('aria-label', btn.getAttribute('title'));
}

updateToggleIcon(document.documentElement.getAttribute('data-theme') || 'dark');

document.addEventListener('click', (e) => {
  const toggle = e.target.closest('#theme-toggle');
  if (!toggle) return;
  const root = document.documentElement;
  const current = root.getAttribute('data-theme') || 'dark';
  const next = current === 'dark' ? 'light' : 'dark';
  root.setAttribute('data-theme', next);
  localStorage.setItem('theme', next);
  updateToggleIcon(next);
});

(function initNavToggle() {
  const navToggle = document.getElementById('nav-toggle');
  const nav = document.querySelector('nav.nav-links');
  if (!navToggle || !nav) return;
  navToggle.addEventListener('click', (e) => {
    e.preventDefault();
    e.stopPropagation();
    const open = nav.classList.toggle('open');
    navToggle.setAttribute('aria-expanded', String(open));
    navToggle.setAttribute('aria-label', open ? 'Close navigation' : 'Open navigation');
  });
  document.addEventListener('click', (e) => {
    if (nav.classList.contains('open') && !nav.contains(e.target) && !navToggle.contains(e.target)) {
      nav.classList.remove('open');
      navToggle.setAttribute('aria-expanded', 'false');
      navToggle.setAttribute('aria-label', 'Open navigation');
    }
  });
})();

const CHUNK_UPLOAD_SIZE = 8 * 1024 * 1024;

async function uploadFileInChunks(file, csrfToken, onSessionCreated, onProgress) {
  const startResponse = await fetch('/api/uploads', {
    method: 'POST',
    credentials: 'same-origin',
    headers: {
      'Content-Type': 'application/json',
      'X-CSRF-Token': csrfToken
    },
    body: JSON.stringify({ filename: file.name, size: file.size })
  });
  if (!startResponse.ok) {
    throw new Error(await getUploadError(startResponse));
  }

  const session = await startResponse.json();
  onSessionCreated(session);
  let uploadedBytes = 0;
  for (let index = 0; index < session.chunk_count; index += 1) {
    const start = index * session.chunk_size;
    const chunk = file.slice(start, Math.min(start + session.chunk_size, file.size));
    let lastError;

    for (let attempt = 0; attempt < 3; attempt += 1) {
      try {
        await sendUploadChunk(session, index, chunk, csrfToken, loaded => {
          onProgress(uploadedBytes + loaded, file.size, index + 1, session.chunk_count);
        });
        lastError = null;
        break;
      } catch (error) {
        lastError = error;
      }
    }

    if (lastError) throw lastError;
    uploadedBytes += chunk.size;
    onProgress(uploadedBytes, file.size, index + 1, session.chunk_count);
  }

  const completeResponse = await fetch(`/api/uploads/${session.upload_id}/complete`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {
      'X-CSRF-Token': csrfToken,
      'X-Upload-Token': session.token
    }
  });
  if (!completeResponse.ok) {
    throw new Error(await getUploadError(completeResponse));
  }
  return session;
}

function sendUploadChunk(session, index, chunk, csrfToken, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open('PUT', `/api/uploads/${session.upload_id}/chunks/${index}`);
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.setRequestHeader('X-CSRF-Token', csrfToken);
    xhr.setRequestHeader('X-Upload-Token', session.token);
    xhr.upload.addEventListener('progress', event => {
      onProgress(event.loaded);
    });
    xhr.addEventListener('load', () => {
      if (xhr.status === 204) {
        resolve();
      } else {
        reject(new Error(getXhrUploadError(xhr)));
      }
    });
    xhr.addEventListener('error', () => reject(new Error('Connection interrupted.')));
    xhr.addEventListener('abort', () => reject(new Error('Upload canceled.')));
    xhr.send(chunk);
  });
}

async function getUploadError(response) {
  try {
    const body = await response.json();
    if (typeof body.detail === 'string') return body.detail;
  } catch {
    // Report the status when the server does not return JSON.
  }
  return `Upload failed (HTTP ${response.status}).`;
}

function getXhrUploadError(xhr) {
  try {
    const body = JSON.parse(xhr.responseText);
    if (typeof body.detail === 'string') return body.detail;
  } catch {
    // Report the status when the server does not return JSON.
  }
  return xhr.status ? `Upload failed (HTTP ${xhr.status}).` : 'Connection interrupted.';
}

function submitUploadForm(form, formData, progressBar, progressStatus) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open((form.method || 'POST').toUpperCase(), form.action || window.location.href);
    xhr.upload.addEventListener('progress', event => {
      if (event.lengthComputable && event.total) {
        const percent = Math.min(100, Math.floor(event.loaded / event.total * 100));
        progressBar.value = percent;
      }
      progressStatus.textContent = 'Saving submission…';
    });
    xhr.addEventListener('load', () => {
      if (xhr.status >= 200 && xhr.status < 300 &&
          (xhr.getResponseHeader('content-type') || '').includes('text/html')) {
        const responseUrl = new URL(xhr.responseURL, window.location.href);
        if (responseUrl.origin !== window.location.origin) {
          // Never document.write a response from an unexpected origin.
          reject(new Error('Received a response from an unexpected origin.'));
          return;
        }
        window.history.replaceState(window.history.state, '', responseUrl.href);
        document.open();
        document.write(xhr.responseText);
        document.close();
        resolve();
      } else {
        reject(new Error(getXhrUploadError(xhr)));
      }
    });
    xhr.addEventListener('error', () => reject(new Error('Check your connection and try again.')));
    xhr.addEventListener('abort', () => reject(new Error('Upload canceled.')));
    xhr.send(formData);
  });
}

document.addEventListener('DOMContentLoaded', () => {
  document.querySelectorAll('form[enctype="multipart/form-data"]').forEach(form => {
    const fileInput = form.querySelector('input[type="file"]');
    const progressContainer = form.querySelector('.upload-progress');
    const progressBar = form.querySelector('.upload-progress-bar');
    const progressStatus = form.querySelector('.upload-progress-status');
    if (!fileInput || !progressContainer || !progressBar || !progressStatus) return;

    form.addEventListener('submit', event => {
      if (!fileInput.files.length || form.dataset.uploading === 'true') return;

      event.preventDefault();
      form.dataset.uploading = 'true';
      form.setAttribute('aria-busy', 'true');
      progressContainer.hidden = false;
      progressBar.hidden = false;
      progressBar.value = 0;
      progressStatus.setAttribute('role', 'status');
      progressStatus.textContent = 'Uploading file…';
      const submitButtons = [...form.querySelectorAll('button[type="submit"], input[type="submit"]')];
      submitButtons.forEach(button => { button.disabled = true; });

      const selectedFile = fileInput.files[0];
      if (selectedFile.size > CHUNK_UPLOAD_SIZE) {
        const formData = new FormData(form);
        formData.delete(fileInput.name);
        const csrfToken = String(formData.get('csrf_token') || '');
        let session = null;

        (async () => {
          try {
            session = await uploadFileInChunks(
              selectedFile,
              csrfToken,
              uploadSession => { session = uploadSession; },
              (loaded, total, currentChunk, chunkCount) => {
                const percent = Math.min(100, Math.floor(loaded / total * 100));
                progressBar.value = percent;
                progressStatus.textContent =
                  `Uploading file… ${percent}% (chunk ${currentChunk}/${chunkCount})`;
              }
            );
            formData.set('chunked_upload_id', session.upload_id);
            formData.set('chunked_upload_token', session.token);
            progressBar.value = 100;
            progressStatus.textContent = 'Upload complete. Saving submission…';
            await submitUploadForm(form, formData, progressBar, progressStatus);
          } catch (error) {
            if (session) {
              try {
                const cleanupResponse = await fetch(`/api/uploads/${session.upload_id}`, {
                  method: 'DELETE',
                  credentials: 'same-origin',
                  headers: {
                    'X-CSRF-Token': csrfToken,
                    'X-Upload-Token': session.token
                  }
                });
                if (!cleanupResponse.ok && cleanupResponse.status !== 404) {
                  console.error('Could not clean up failed upload session', cleanupResponse.status);
                }
              } catch (cleanupError) {
                console.error('Could not clean up failed upload session', cleanupError);
              }
            }
            progressBar.hidden = true;
            progressContainer.hidden = false;
            progressStatus.textContent = error.message || 'Upload failed. Try again.';
            progressStatus.setAttribute('role', 'alert');
            form.removeAttribute('aria-busy');
            delete form.dataset.uploading;
            submitButtons.forEach(button => { button.disabled = false; });
          }
        })();
        return;
      }

      const xhr = new XMLHttpRequest();
      xhr.open((form.method || 'POST').toUpperCase(), form.action || window.location.href);
      xhr.upload.addEventListener('progress', uploadEvent => {
        if (!uploadEvent.lengthComputable || !uploadEvent.total) {
          progressBar.removeAttribute('value');
          progressStatus.textContent = 'Uploading file…';
          return;
        }
        const percent = Math.min(100, Math.floor(uploadEvent.loaded / uploadEvent.total * 100));
        progressBar.value = percent;
        progressStatus.textContent = `Uploading file… ${percent}%`;
      });
      xhr.upload.addEventListener('load', () => {
        progressBar.value = 100;
        progressStatus.textContent = 'Upload sent. Processing on server…';
      });
      xhr.addEventListener('load', () => {
        if (xhr.status >= 200 && xhr.status < 300 &&
            (xhr.getResponseHeader('content-type') || '').includes('text/html') &&
            new URL(xhr.responseURL, window.location.href).origin === window.location.origin) {
          // Only rewrite the document for same-origin HTML responses.
          const responseUrl = new URL(xhr.responseURL, window.location.href);
          window.history.replaceState(window.history.state, '', responseUrl.href);
          document.open();
          document.write(xhr.responseText);
          document.close();
          return;
        }

        let detail = '';
        try {
          const response = JSON.parse(xhr.responseText);
          if (typeof response.detail === 'string') detail = ` ${response.detail}`;
        } catch {
          // Non-JSON error responses are reported by status code below.
        }
        progressBar.hidden = true;
        progressContainer.hidden = false;
        progressStatus.textContent = xhr.status
          ? `Upload failed (HTTP ${xhr.status}).${detail}`
          : 'Upload failed. Check your connection and try again.';
        progressStatus.setAttribute('role', 'alert');
        form.removeAttribute('aria-busy');
        delete form.dataset.uploading;
        submitButtons.forEach(button => { button.disabled = false; });
      });
      xhr.addEventListener('error', () => {
        progressBar.hidden = true;
        progressContainer.hidden = false;
        progressStatus.textContent = 'Upload failed. Check your connection and try again.';
        progressStatus.setAttribute('role', 'alert');
        form.removeAttribute('aria-busy');
        delete form.dataset.uploading;
        submitButtons.forEach(button => { button.disabled = false; });
      });
      xhr.addEventListener('abort', () => {
        progressBar.hidden = true;
        progressContainer.hidden = false;
        progressStatus.textContent = 'Upload canceled.';
        progressStatus.setAttribute('role', 'status');
        form.removeAttribute('aria-busy');
        delete form.dataset.uploading;
        submitButtons.forEach(button => { button.disabled = false; });
      });
      xhr.send(new FormData(form));
    });
  });

  // Copy magnet link helper
  document.querySelectorAll('[data-copy]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const text = btn.getAttribute('data-copy');
      try {
        await navigator.clipboard.writeText(text);
        const old = btn.textContent;
        btn.textContent = 'Copied!';
        setTimeout(() => btn.textContent = old, 1200);
      } catch (err) {
        console.error('Copy failed', err);
      }
    });
  });

  // Confirm destructive actions
  document.querySelectorAll('[data-confirm]').forEach(el => {
    el.addEventListener('submit', (e) => {
      const msg = el.getAttribute('data-confirm');
      if (!confirm(msg)) e.preventDefault();
    });
  });

document.addEventListener('htmx:afterSwap', (e) => {
    if (e.detail.target.id === 'file-info') {
      e.detail.target.style.display = 'block';
    }
  });

  // Directory-browser file-info panel toggles (avoid inline handlers for CSP).
  document.addEventListener('click', (e) => {
    const trigger = e.target.closest('[data-action="show-file-info"]');
    if (trigger) {
      const panel = document.getElementById('file-info');
      if (panel) panel.style.display = 'block';
      return;
    }
    const closer = e.target.closest('[data-action="hide-file-info"]');
    if (closer) {
      const panel = document.getElementById('file-info');
      if (panel) panel.style.display = 'none';
    }
  });
});

function attachCopyButtons() {
  document.querySelectorAll('[data-copy]').forEach(btn => {
    if (btn.dataset.copyBound) return;
    btn.dataset.copyBound = 'true';
    btn.addEventListener('click', async () => {
      const text = btn.getAttribute('data-copy');
      try {
        await navigator.clipboard.writeText(text);
        const old = btn.textContent;
        btn.textContent = 'Copied!';
        setTimeout(() => btn.textContent = old, 1200);
      } catch (err) {
        console.error('Copy failed', err);
      }
    });
  });
}
attachCopyButtons();

document.addEventListener('click', event => {
  const toggle = event.target.closest('[data-toggle-versions]');
  if (!toggle) return;
  const group = toggle.closest('tbody[data-sort-group]');
  if (!group) return;

  const expanded = toggle.getAttribute('aria-expanded') === 'true';
  group.querySelectorAll('tr[data-version-row]').forEach(row => {
    row.hidden = expanded;
  });
  toggle.setAttribute('aria-expanded', String(!expanded));
  toggle.setAttribute(
    'aria-label',
    `${expanded ? 'Show' : 'Hide'} ${toggle.querySelector('.version-count').textContent} versions for ${toggle.dataset.gameTitle}`
  );
  toggle.querySelector('.version-toggle-icon').textContent = expanded ? '▸' : '▾';
});

// Generic dropdown toggle helper (replaces inline onclick handlers for CSP).
document.addEventListener('click', event => {
  const button = event.target.closest('[data-action="toggle-dropdown"]');
  if (!button) return;
  const dropdown = button.closest('.dropdown');
  if (!dropdown) return;
  const open = dropdown.classList.toggle('open');
  button.setAttribute('aria-expanded', String(open));
});

// Close dropdowns when clicking outside.
document.addEventListener('click', event => {
  if (event.target.closest('.dropdown')) return;
  document.querySelectorAll('.dropdown.open').forEach(dropdown => {
    dropdown.classList.remove('open');
    const button = dropdown.querySelector('[data-action="toggle-dropdown"]');
    if (button) button.setAttribute('aria-expanded', 'false');
  });
});

function sortTableByColumn(table, columnIndex, direction) {
  const bodies = [...table.tBodies];
  if (!bodies.length) return;
  const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
  const header = table.tHead?.rows[0]?.cells[columnIndex];
  const sortByLink = /^(actions?|download)$/i.test(header?.textContent.trim() || '');
  const compareRows = (left, right) => {
    const leftCell = left.cells[columnIndex];
    const rightCell = right.cells[columnIndex];
    const leftValue = leftCell?.dataset.sortValue ||
      leftCell?.querySelector('time')?.dateTime ||
      leftCell?.querySelector('details > summary')?.textContent.trim() ||
      (sortByLink && leftCell?.querySelector('a[href]')?.getAttribute('href')) ||
      leftCell?.textContent.trim() || '';
    const rightValue = rightCell?.dataset.sortValue ||
      rightCell?.querySelector('time')?.dateTime ||
      rightCell?.querySelector('details > summary')?.textContent.trim() ||
      (sortByLink && rightCell?.querySelector('a[href]')?.getAttribute('href')) ||
      rightCell?.textContent.trim() || '';
    if (!leftValue && rightValue) return 1;
    if (leftValue && !rightValue) return -1;
    return collator.compare(leftValue, rightValue) * direction;
  };

  if (bodies.some(body => body.hasAttribute('data-sort-group'))) {
    bodies.sort((left, right) => compareRows(left.rows[0], right.rows[0]));
    bodies.forEach(body => table.appendChild(body));
    return;
  }

  const body = bodies[0];
  const rows = [...body.rows];
  rows.sort(compareRows);
  rows.forEach(row => body.appendChild(row));
}

function initializeSortableTables(root = document) {
  root.querySelectorAll('table.data-table').forEach(table => {
    if (table.dataset.sortableInitialized) return;
    const headers = [...table.querySelectorAll(':scope > thead > tr > th')];
    if (!headers.length) return;
    table.dataset.sortableInitialized = 'true';
    headers.forEach((header, index) => {
      header.dataset.sortColumn = String(index);
      header.tabIndex = 0;
      header.setAttribute('aria-sort', 'none');
      header.setAttribute('aria-label', `Sort by ${header.textContent.trim()}`);
    });

    const defaultHeader = headers.find(header => header.hasAttribute('data-sort-default')) ||
      headers.find(header => /^(game title|title|name|username|contributor|game)$/i
        .test(header.textContent.trim())) ||
      headers[0];
    const defaultIndex = Number(defaultHeader.dataset.sortColumn);
    table.dataset.sortColumn = String(defaultIndex);
    table.dataset.sortDirection = '1';
    defaultHeader.setAttribute('aria-sort', 'ascending');
    sortTableByColumn(table, defaultIndex, 1);
  });
}

document.addEventListener('click', event => {
  const header = event.target.closest('table.data-table thead th[data-sort-column]');
  if (!header) return;
  const table = header.closest('table.data-table');
  // Column sorting fights with manual drag order; block it while reordering.
  if (table.classList.contains('reorder-mode')) return;
  const columnIndex = Number(header.dataset.sortColumn);
  const sameColumn = Number(table.dataset.sortColumn) === columnIndex;
  const direction = sameColumn && table.dataset.sortDirection === '1' ? -1 : 1;
  table.dataset.sortColumn = String(columnIndex);
  table.dataset.sortDirection = String(direction);
  table.querySelectorAll(':scope > thead > tr > th').forEach(item => {
    item.setAttribute('aria-sort', 'none');
  });
  header.setAttribute('aria-sort', direction === 1 ? 'ascending' : 'descending');
  sortTableByColumn(table, columnIndex, direction);
});

document.addEventListener('keydown', event => {
  if ((event.key === 'Enter' || event.key === ' ') &&
      event.target.matches('table.data-table thead th[data-sort-column]')) {
    event.preventDefault();
    event.target.click();
  }
});

document.addEventListener('DOMContentLoaded', () => initializeSortableTables());
document.addEventListener('htmx:afterSwap', event => {
  initializeSortableTables(event.detail.target);
});

// Drag-to-reorder rows on the admin version list. Enabled manually via the
// "Edit versions order" button so the table stays sortable by default.
(function initVersionReorder() {
  const editButton = document.getElementById('edit-version-order');
  const table = document.getElementById('versions-table');
  const form = document.getElementById('version-order-form');
  const orderInput = document.getElementById('version-order-input');
  const saveButton = document.getElementById('save-version-order');
  const cancelButton = document.getElementById('cancel-version-order');
  const hint = document.getElementById('reorder-hint');
  if (!editButton || !table || !form || !orderInput || !saveButton || !cancelButton) {
    return;
  }
  const tbody = table.tBodies[0];
  let draggedRow = null;

  function setReorderMode(enabled) {
    table.classList.toggle('reorder-mode', enabled);
    [...tbody.rows].forEach(row => {
      row.draggable = enabled;
      if (enabled) {
        row.setAttribute('tabindex', '0');
      } else {
        row.removeAttribute('tabindex');
      }
    });
    editButton.hidden = enabled;
    form.hidden = !enabled;
    cancelButton.hidden = !enabled;
    if (hint) hint.hidden = !enabled;
    syncOrder();
    if (enabled) {
      const firstRow = tbody.rows[0];
      if (firstRow) firstRow.focus();
    }
  }

  function syncOrder() {
    orderInput.value = [...tbody.rows]
      .map(row => row.dataset.versionId)
      .join(',');
  }

  function rowAfterPointer(y) {
    let closest = { offset: Number.NEGATIVE_INFINITY, element: null };
    [...tbody.rows].forEach(row => {
      if (row === draggedRow) return;
      const box = row.getBoundingClientRect();
      const offset = y - box.top - box.height / 2;
      if (offset < 0 && offset > closest.offset) {
        closest = { offset, element: row };
      }
    });
    return closest.element;
  }

  editButton.addEventListener('click', () => setReorderMode(true));
  cancelButton.addEventListener('click', () => window.location.reload());

  tbody.addEventListener('dragstart', event => {
    const row = event.target.closest('tr[data-version-id]');
    if (!row) return;
    draggedRow = row;
    row.classList.add('dragging');
    if (event.dataTransfer) {
      event.dataTransfer.effectAllowed = 'move';
      event.dataTransfer.setData('text/plain', row.dataset.versionId);
    }
  });

  tbody.addEventListener('dragover', event => {
    if (!draggedRow) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'move';
    const afterRow = rowAfterPointer(event.clientY);
    if (afterRow) {
      tbody.insertBefore(draggedRow, afterRow);
    } else if (tbody.lastElementChild !== draggedRow) {
      tbody.appendChild(draggedRow);
    }
    syncOrder();
  });

  tbody.addEventListener('drop', event => {
    if (draggedRow) event.preventDefault();
  });

  tbody.addEventListener('dragend', () => {
    if (draggedRow) draggedRow.classList.remove('dragging');
    draggedRow = null;
    syncOrder();
  });

  // Keyboard fallback for moving rows (and for touch devices without DnD).
  tbody.addEventListener('keydown', event => {
    if (!event.altKey || (event.key !== 'ArrowUp' && event.key !== 'ArrowDown')) {
      return;
    }
    const row = event.target.closest('tr[data-version-id]');
    if (!row || !table.classList.contains('reorder-mode')) return;
    event.preventDefault();
    if (event.key === 'ArrowUp' && row.previousElementSibling) {
      tbody.insertBefore(row, row.previousElementSibling);
    } else if (event.key === 'ArrowDown' && row.nextElementSibling) {
      tbody.insertBefore(row.nextElementSibling, row);
    } else {
      return;
    }
    row.focus();
    syncOrder();
  });

  form.addEventListener('submit', () => {
    syncOrder();
    saveButton.disabled = true;
    saveButton.textContent = 'Saving…';
  });
})();
