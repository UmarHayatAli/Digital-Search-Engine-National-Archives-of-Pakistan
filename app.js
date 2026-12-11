// Where the backend is. The GitHub Pages and Vercel copies of this page talk to the PC through ngrok.
// Any other copy (the ngrok address itself, or a test server such as http://localhost:8001)
// talks to the server that sent it, so a test copy can never reach the live backend by mistake.
const NGROK_BACKEND_URL = "https://dispense-footman-imprudent.ngrok-free.dev";
const API_BASE_URL = /(^|\.)(github\.io|vercel\.app)$/.test(location.hostname) ? NGROK_BACKEND_URL : "";
let pageGroups=[], currentIndex=0, currentCoords=[], currentImg=null;
let currentDigitalData = null;
let currentSearchQuery = '';
let currentMode = 'exact';

// --- SAFE HTML: page text and corrections come from the public, so they are never inserted raw ---
// DOMParser builds an inert document (no scripts run, no images load). Only plain formatting tags
// are copied across, with no attributes, so event handlers, iframes, links and styles are dropped.
const SAFE_TAGS = new Set(['P','BR','B','STRONG','I','EM','U','S','SUB','SUP','UL','OL','LI','BLOCKQUOTE','H1','H2','H3','H4','SPAN','DIV']);
const DROP_WITH_CONTENT = new Set(['SCRIPT','STYLE','IFRAME','FRAME','FRAMESET','OBJECT','EMBED','TEMPLATE','SVG','MATH','NOSCRIPT','TEXTAREA','SELECT','OPTION','BUTTON','INPUT','FORM','HEAD','TITLE','LINK','META','BASE','AUDIO','VIDEO','CANVAS']);
function copySafeNodes(source, target) {
    source.childNodes.forEach(node => {
        if (node.nodeType === Node.TEXT_NODE) {
            target.appendChild(document.createTextNode(node.nodeValue));
        } else if (node.nodeType === Node.ELEMENT_NODE) {
            const tag = node.tagName.toUpperCase();
            if (DROP_WITH_CONTENT.has(tag)) return;
            if (SAFE_TAGS.has(tag)) {
                const clean = document.createElement(tag.toLowerCase());
                copySafeNodes(node, clean);
                target.appendChild(clean);
            } else {
                copySafeNodes(node, target); // unknown tag: keep its text, drop the tag
            }
        }
    });
}
function setSafeHTML(element, html) {
    const doc = new DOMParser().parseFromString(String(html || ''), 'text/html');
    element.replaceChildren();
    copySafeNodes(doc.body, element);
}
function htmlToText(html) {
    return new DOMParser().parseFromString(String(html || ''), 'text/html').body.textContent || '';
}
function escapeHTML(text) {
    return String(text).replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
}

// --- PAGE LOADER: one place that fetches page images and page text ---
// Every request goes through ngrok (about 0.6 s each) and page images are large, so:
//  - results are cached, so going back to a page or a prefetched page is instant;
//  - downloads that are no longer wanted are cancelled when the reader moves on;
//  - each caller passes a view number and ignores results for an older view, so the scan
//    and the text on screen always belong to the same page, however fast pages are turned.
const NGROK_HEADERS = { 'ngrok-skip-browser-warning': 'true' };
const pageCache = new Map();           // key -> { promise, controller, done }
const PAGE_CACHE_LIMIT = 16;
const TEXT_CACHE_MS = 2 * 60 * 1000;   // page text can change when a correction is approved

function pageImageUrl(bookId, page) {
    // encodeURIComponent keeps titles containing # ? % or spaces working
    return `${API_BASE_URL}/images/${encodeURIComponent(bookId)}/page_${page}.jpg`;
}
function parseReaderUrl(url) {
    const parts = String(url || '').split('?')[0].split('/');
    const m = (parts[parts.length - 1] || '').match(/page_(\d+)\.jpg/i);
    let bookId = parts[parts.length - 2] || '';
    try { bookId = decodeURIComponent(bookId); } catch (e) { /* keep as is */ }
    return { bookId, page: m ? parseInt(m[1], 10) : null };
}
function imageInUse(objectUrl) {
    return ['modalImage', 'leftImage', 'adminViewImage'].some(id => {
        const el = document.getElementById(id);
        return el && el.src === objectUrl;
    });
}
function forgetCacheEntry(key) {
    const entry = pageCache.get(key);
    if (!entry) return;
    pageCache.delete(key);
    if (!entry.done) entry.controller.abort();
    entry.promise.then(v => { if (v && v.objectUrl && !imageInUse(v.objectUrl)) URL.revokeObjectURL(v.objectUrl); }).catch(() => {});
}
function cachedFetch(key, loader) {
    const hit = pageCache.get(key);
    if (hit && !(hit.expires && hit.expires < Date.now())) {
        pageCache.delete(key); pageCache.set(key, hit);   // most recently used goes last
        return hit.promise;
    }
    if (hit) forgetCacheEntry(key);
    const controller = new AbortController();
    const entry = { controller, done: false, expires: key.startsWith('txt:') ? Date.now() + TEXT_CACHE_MS : 0 };
    entry.promise = loader(controller.signal).then(v => {
        entry.done = true;
        if (!v.ok && !v.missing) pageCache.delete(key);   // do not keep network failures
        return v;
    });
    pageCache.set(key, entry);
    while (pageCache.size > PAGE_CACHE_LIMIT) forgetCacheEntry(pageCache.keys().next().value);
    return entry.promise;
}
async function fetchWithRetry(url, signal, attempts = 3) {
    for (let i = 0; i < attempts; i++) {
        try {
            const res = await fetch(url, { headers: NGROK_HEADERS, signal });
            if (res.status === 404) return { res, missing: true };
            if (res.ok) return { res };
        } catch (e) {
            if (signal.aborted) return { aborted: true };
        }
        if (i < attempts - 1) await new Promise(r => setTimeout(r, 700 * (i + 1)));
    }
    return {};
}
function fetchPageImage(bookId, page) {
    const url = pageImageUrl(bookId, page);
    return cachedFetch('img:' + url, async signal => {
        const r = await fetchWithRetry(url, signal);
        if (r.missing) return { ok: false, missing: true };
        if (!r.res) return { ok: false };
        return { ok: true, objectUrl: URL.createObjectURL(await r.res.blob()) };
    });
}
function fetchPageText(bookId, page) {
    const url = `${API_BASE_URL}/api/page/${encodeURIComponent(bookId)}/${encodeURIComponent(page)}`;
    return cachedFetch('txt:' + url, async signal => {
        const r = await fetchWithRetry(url, signal);
        if (r.missing) return { ok: false, missing: true };
        if (!r.res) return { ok: false };
        const data = await r.res.json();
        // An empty list is a real page with no recognisable text (a blank cover, a stamp, a picture)
        return Array.isArray(data) ? { ok: true, data } : { ok: false, missing: true };
    });
}
function forgetPageText(bookId, page) {
    forgetCacheEntry('txt:' + `${API_BASE_URL}/api/page/${encodeURIComponent(bookId)}/${encodeURIComponent(page)}`);
}
// Keep only the pages the reader may need next; cancel other unfinished downloads
function cancelUnwantedDownloads(bookId, page) {
    const wanted = new Set();
    for (const p of [page - 1, page, page + 1]) {
        wanted.add('img:' + pageImageUrl(bookId, p));
        wanted.add('txt:' + `${API_BASE_URL}/api/page/${encodeURIComponent(bookId)}/${encodeURIComponent(p)}`);
    }
    for (const [key, entry] of [...pageCache]) {
        if (!entry.done && !wanted.has(key)) forgetCacheEntry(key);
    }
}
// Number of pages in a book, so the reader can stop at the last page (asked once per book)
const pageCountCache = new Map();
function fetchPageCount(bookId) {
    if (!pageCountCache.has(bookId)) {
        const p = fetch(`${API_BASE_URL}/api/book-pages/${encodeURIComponent(bookId)}`, { headers: NGROK_HEADERS })
            .then(r => r.ok ? r.json() : null).then(d => (d && d.pages) || null).catch(() => null);
        p.then(n => { if (!n) pageCountCache.delete(bookId); });
        pageCountCache.set(bookId, p);
    }
    return pageCountCache.get(bookId);
}

document.addEventListener('DOMContentLoaded', () => {
    // --- CUSTOM ALERT FUNCTION ---
    const customAlertModal = document.getElementById('customAlertModal');
    const customAlertMessage = document.getElementById('customAlertMessage');
    const customAlertOkBtn = document.getElementById('customAlertOkBtn');
    
    window.showCustomAlert = function(message) {
        customAlertMessage.textContent = message;
        // Brute-force the display to flex, bypassing CSS entirely
        customAlertModal.style.display = 'flex'; 
    };
    
    customAlertOkBtn.addEventListener('click', () => {
        // Brute-force it back to hidden
        customAlertModal.style.display = 'none'; 
    });

  const searchInput        = document.getElementById('searchInput');
  const searchBtn          = document.getElementById('searchBtn');
  const searchBookSelect   = document.getElementById('searchBookSelect');
  const searchPageInput    = document.getElementById('searchPageInput');
  const loadingMsg         = document.getElementById('loadingMsg');
  const resultCounter      = document.getElementById('resultCounter');
  const prevBtn            = document.getElementById('prevBtn');
  const nextBtn            = document.getElementById('nextBtn');
  const emptyState         = document.getElementById('emptyState');
  const resultImage        = document.getElementById('resultImage');
  const highlightOverlay   = document.getElementById('highlightOverlay');
  const leftImage          = document.getElementById('leftImage');
  const leftImageContainer = document.getElementById('leftImageContainer');
  const documentMetadata   = document.getElementById('documentMetadata');
  const metaBookTitle      = document.getElementById('metaBookTitle');
  const metaPageNum        = document.getElementById('metaPageNum');
  const plIdle             = document.getElementById('plIdle');
  const plStatus           = document.getElementById('plStatus');
  const rIdle              = document.getElementById('rIdle');
  
  currentImg = leftImage;
  
  // --- NEW: Populate Book Dropdown on Load ---
  if (searchBookSelect) {
      fetch(`${API_BASE_URL}/admin/books`, {
          headers: { 'ngrok-skip-browser-warning': 'true' }
      })
          .then(r => r.json())
          .then(data => {
              if (data.books) {
                  data.books.forEach(b => {
                      const opt = document.createElement('option');
                      opt.value = b;
                      opt.textContent = b.replace(/_/g, ' ');
                      searchBookSelect.appendChild(opt);
                  });
                  // Restore dropdown selection if page was refreshed
                  const savedBook = sessionStorage.getItem('searchBook');
                  if (savedBook) searchBookSelect.value = savedBook;
              }
          })
          .catch(e => console.log('Could not load books'));
  }

  searchBtn.addEventListener('click', executeSearch);
  searchInput.addEventListener('keypress', e => { if(e.key==='Enter') executeSearch(); });
  if(searchPageInput) searchPageInput.addEventListener('keypress', e => { if(e.key==='Enter') executeSearch(); });

  function executeSearch(eventOrQuery = null, savedIdx = 0){
    let query = searchInput.value.trim();
    if (typeof eventOrQuery === 'string') query = eventOrQuery;
    
    let bookId = searchBookSelect ? searchBookSelect.value : 'all';
    let pageNum = searchPageInput ? searchPageInput.value.trim() : '';

    // If both the keyword and the page number are empty, do nothing
    if(!query && !pageNum) return;
    
    currentSearchQuery = query; 
    sessionStorage.setItem('searchQuery', query); 
    sessionStorage.setItem('searchBook', bookId);
    sessionStorage.setItem('searchPage', pageNum);

    document.body.classList.remove('has-result'); // phones hide the scan panel until there is a page to show
    searchBtn.disabled = true;
    loadingMsg.style.display = 'flex';
    emptyState.style.display = 'none';
    resultImage.style.display = 'none';
    leftImageContainer.style.display = 'none';
    plIdle.style.display = 'flex';
    plStatus.classList.remove('on');
    highlightOverlay.textContent = '';
    resultCounter.style.display = 'none';
    prevBtn.style.display = 'none';
    nextBtn.style.display = 'none';
    documentMetadata.style.display = 'none';
    rIdle.style.display = 'none';
    
    // NEW: Pass all three parameters to the backend
    let fetchUrl = `${API_BASE_URL}/search?query=${encodeURIComponent(query)}&book_id=${encodeURIComponent(bookId)}&page=${encodeURIComponent(pageNum)}`;
    
    fetch(fetchUrl, {
        headers: { 'ngrok-skip-browser-warning': 'true' }
    })
      .then(async r=>{
        if(!r.ok) {
          // The server said why (search failed, too many searches): show that instead of "cannot connect"
          const body = await r.json().catch(() => ({}));
          throw new Error(body.error || body.detail || `The search could not be completed (error ${r.status}). Please try again.`);
        }
        return r.json();
      })
      .then(data=>{
        if(data.length===0){
          rIdle.style.display='flex';
          emptyState.textContent='No results found for this query.';
          emptyState.style.display='block'; return;
        }
        const g={};
        data.forEach(item=>{ if(!g[item.image_url]) g[item.image_url]=[]; g[item.image_url].push(item); });
        pageGroups=Object.values(g); 
        currentIndex = Math.min(savedIdx, pageGroups.length - 1);
        sessionStorage.setItem('searchPageIdx', currentIndex);
        renderPage(currentIndex);
      })
      .catch(err=>{
        rIdle.style.display='flex';
        // fetch() rejects with a TypeError when the server cannot be reached at all
        emptyState.textContent = (err instanceof TypeError || !err || !err.message)
            ? 'Cannot connect to the archive server. Please try again later.'
            : err.message;
        emptyState.style.display='block';
      })
      .finally(()=>{ searchBtn.disabled=false; loadingMsg.style.display='none'; });
  }
  
  function renderPage(idx){
    const pd=pageGroups[idx];
    if(!pd||!pd.length) return;
    currentCoords=pd; rIdle.style.display='none';
    document.body.classList.add('has-result');
    metaBookTitle.textContent=pd[0].book_id;
    metaPageNum.textContent=pd[0].page_number.replace('_',' ').toUpperCase();
    documentMetadata.style.display='flex';
    resultCounter.textContent=`${idx+1} of ${pageGroups.length}`;
    resultCounter.style.display='inline-block';
    prevBtn.style.display=idx>0?'inline-block':'none';
    nextBtn.style.display=idx<pageGroups.length-1?'inline-block':'none';
    emptyState.style.display='none';
    highlightOverlay.textContent=''; 
    const bookId = pd[0].book_id, pageNo = parseInt(pd[0].page_number, 10);
    const targetUrl = pageImageUrl(bookId, pageNo);
    currentOriginalImageUrl = targetUrl;
    leftImageContainer.style.display='block'; plIdle.style.display='none';
    plStatus.textContent=pd[0].page_number.replace('_',' ').toUpperCase(); plStatus.classList.add('on');

    // Only the newest result may set the picture: a slow image for an earlier result is ignored.
    // Until it arrives, the previous picture is faded right down under a loading bar, so it is
    // never mistaken for the page named beside it.
    const viewId = ++resultViewId;
    showPageLoader(leftImageContainer, leftImage, `Loading page ${pageNo}…`);
    fetchPageImage(bookId, pageNo).then(r => {
        if (viewId !== resultViewId) return;
        hidePageLoader(leftImageContainer, leftImage);
        if (r.ok) {
            leftImage.onload = () => drawHL(leftImage, currentCoords, highlightOverlay);
            leftImage.src = r.objectUrl;
        } else {
            leftImage.removeAttribute('src');
            leftImage.alt = 'Page image not available';
        }
    });
    // Fetch the next result's picture in the background so "Next" is instant
    const nextGroup = pageGroups[idx + 1];
    if (nextGroup && nextGroup.length) fetchPageImage(nextGroup[0].book_id, parseInt(nextGroup[0].page_number, 10));
  }
  
  function drawHL(imgEl, coords, overlayEl) {
    overlayEl.innerHTML = '';
  }

  // --- Page loading indicator: a moving bar and a label over a strongly faded picture ---
  function showPageLoader(container, img, label) {
    let loader = container.querySelector(':scope > .page-loader');
    if (!loader) {
        loader = document.createElement('div');
        loader.className = 'page-loader';
        loader.setAttribute('role', 'status');
        loader.innerHTML = '<div class="page-loader-track"><div class="page-loader-bar"></div></div><div class="page-loader-label"></div>';
        container.appendChild(loader);
    }
    loader.querySelector('.page-loader-label').textContent = label;
    container.classList.add('is-loading');
    img.style.opacity = '0.08';
  }
  function hidePageLoader(container, img) {
    container.classList.remove('is-loading');
    img.style.opacity = '1';
  }
  
  prevBtn.addEventListener('click',()=>{ 
      if(currentIndex>0){
          currentIndex--;
          sessionStorage.setItem('searchPageIdx', currentIndex);
          renderPage(currentIndex);
      } 
  });
  nextBtn.addEventListener('click',()=>{ 
      if(currentIndex<pageGroups.length-1){
          currentIndex++;
          sessionStorage.setItem('searchPageIdx', currentIndex);
          renderPage(currentIndex);
      } 
  });
  
  let rt;
  window.addEventListener('resize',()=>{
    clearTimeout(rt); rt=setTimeout(()=>{
      if(!currentImg||!currentCoords.length||leftImageContainer.style.display==='none') return;
      drawHL(leftImage, currentCoords, highlightOverlay);
      if(readerModal.classList.contains('open')) {
         drawHL(modalImage, currentDigitalData, modalHighlightOverlay);
      }
    },150);
  });
  
  const aboutModal   = document.getElementById('aboutModal');
  const openAboutBtn = document.getElementById('openAboutBtn');
  const closeAboutBtn= document.getElementById('closeAboutBtn');
  openAboutBtn.addEventListener('click',()=>aboutModal.classList.add('open'));
  closeAboutBtn.addEventListener('click',()=>aboutModal.classList.remove('open'));
  aboutModal.addEventListener('click',e=>{ if(e.target===aboutModal) aboutModal.classList.remove('open'); });

  // ---------------- DOWNLOAD BOOKS (digital text PDF) ----------------
  const downloadsModal = document.getElementById('downloadsModal');
  const dlList = document.getElementById('dlList');
  const dlFilter = document.getElementById('dlFilter');
  const dlCount = document.getElementById('dlCount');
  const dlGoBtn = document.getElementById('dlGoBtn');
  const dlProgress = document.getElementById('dlProgress');
  let dlMaxBooks = 5, dlBusy = false;
  const dlSelected = new Set();
  const bookLabel = b => b.replace(/_/g, ' ');

  // Save a file the browser received (works for both the ngrok and the same-site setup)
  function saveBlob(blob, filename) {
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url; a.download = filename;
      document.body.appendChild(a); a.click(); a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
  }
  async function errorText(res) {
      try { const d = await res.json(); return d.detail || d.error || d.message || `Error ${res.status}`; }
      catch (e) { return `Error ${res.status}`; }
  }

  function updateDlCount() {
      const n = dlSelected.size;
      dlCount.textContent = n ? `${n} of ${dlMaxBooks} selected` : 'No books selected';
      dlCount.classList.toggle('dl-count-full', n >= dlMaxBooks);
      dlGoBtn.disabled = !n || dlBusy;
      dlGoBtn.textContent = n > 1 ? `Download ${n} Books` : 'Download';
      dlList.querySelectorAll('input[type=checkbox]').forEach(cb => {
          cb.disabled = dlBusy || (!cb.checked && n >= dlMaxBooks);
          cb.closest('.dl-item').classList.toggle('dl-item-off', cb.disabled && !cb.checked);
      });
  }

  function filterDlList() {
      const q = dlFilter.value.trim().toLowerCase();
      let shown = 0;
      dlList.querySelectorAll('.dl-item').forEach(it => {
          const hit = !q || it.dataset.search.includes(q);
          it.style.display = hit ? '' : 'none';
          if (hit) shown++;
      });
      let none = dlList.querySelector('.dl-nomatch');
      if (!shown && dlList.querySelector('.dl-item')) {
          if (!none) { none = document.createElement('div'); none.className = 'dl-empty dl-nomatch'; dlList.appendChild(none); }
          none.textContent = 'No book title matches your search.';
      } else if (none) none.remove();
  }

  async function loadDownloadableBooks() {
      dlList.innerHTML = '<div class="dl-empty">Loading books…</div>';
      try {
          const res = await fetch(`${API_BASE_URL}/api/downloads/books`, { headers: NGROK_HEADERS });
          if (!res.ok) throw new Error(await errorText(res));
          const data = await res.json();
          dlMaxBooks = data.max_per_download || 5;
          document.getElementById('dlMax').textContent = dlMaxBooks;
          for (const b of [...dlSelected]) if (!data.books.includes(b)) dlSelected.delete(b);
          dlList.innerHTML = '';
          if (!data.books.length) {
              dlList.innerHTML = '<div class="dl-empty">No books are open for download yet. Please check again later.</div>';
          }
          data.books.forEach(b => {
              const label = document.createElement('label');
              label.className = 'dl-item';
              label.dataset.search = bookLabel(b).toLowerCase();
              const cb = document.createElement('input');
              cb.type = 'checkbox'; cb.value = b; cb.checked = dlSelected.has(b);
              cb.addEventListener('change', () => { cb.checked ? dlSelected.add(b) : dlSelected.delete(b); updateDlCount(); });
              const box = document.createElement('span'); box.className = 'dl-check'; box.setAttribute('aria-hidden', 'true');
              const name = document.createElement('span'); name.className = 'dl-name'; name.textContent = bookLabel(b);
              const tag = document.createElement('span'); tag.className = 'dl-tag'; tag.textContent = 'PDF · Text';
              label.append(cb, box, name, tag);
              dlList.appendChild(label);
          });
          filterDlList();
      } catch (e) {
          dlList.innerHTML = '';
          const err = document.createElement('div'); err.className = 'dl-empty dl-error';
          err.textContent = e instanceof TypeError ? 'Cannot reach the archive server. Please try again in a moment.' : `Could not load the book list: ${e.message}`;
          dlList.appendChild(err);
      }
      updateDlCount();
  }

  function openDownloads() {
      downloadsModal.classList.add('open');
      if (!dlBusy) { dlProgress.innerHTML = ''; loadDownloadableBooks(); }
      setTimeout(() => dlFilter.focus(), 80);
  }
  function closeDownloads() { downloadsModal.classList.remove('open'); }
  window.closeDownloads = closeDownloads;

  document.getElementById('openDownloadsBtn').addEventListener('click', openDownloads);
  document.getElementById('openDownloadsBtn').addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openDownloads(); } });
  document.getElementById('closeDownloadsBtn').addEventListener('click', closeDownloads);
  downloadsModal.addEventListener('click', e => { if (e.target === downloadsModal) closeDownloads(); });
  dlFilter.addEventListener('input', filterDlList);

  // One book after another: the server builds each PDF (fast if it was built before)
  dlGoBtn.addEventListener('click', async () => {
      const books = [...dlSelected];
      if (!books.length || dlBusy) return;
      dlBusy = true; updateDlCount();
      dlProgress.innerHTML = '';
      const rows = books.map(b => {
          const row = document.createElement('div'); row.className = 'dl-row';
          const n = document.createElement('span'); n.className = 'dl-row-name'; n.textContent = bookLabel(b);
          const st = document.createElement('span'); st.className = 'dl-row-status'; st.textContent = 'Waiting';
          row.append(n, st); dlProgress.appendChild(row);
          return { b, row, st };
      });
      let done = 0;
      for (const r of rows) {
          r.row.className = 'dl-row dl-row-busy'; r.st.textContent = 'Preparing PDF…';
          try {
              const res = await fetch(`${API_BASE_URL}/api/downloads/book/${encodeURIComponent(r.b)}`, { headers: NGROK_HEADERS });
              if (!res.ok) throw new Error(await errorText(res));
              const blob = await res.blob();
              saveBlob(blob, `${r.b}.pdf`);
              r.row.className = 'dl-row dl-row-done';
              r.st.textContent = `Downloaded · ${blob.size >= 1048576 ? (blob.size / 1048576).toFixed(1) + ' MB' : Math.max(1, Math.round(blob.size / 1024)) + ' KB'}`;
              dlSelected.delete(r.b); done++;
          } catch (e) {
              r.row.className = 'dl-row dl-row-fail';
              r.st.textContent = e instanceof TypeError ? 'Failed: server not reachable' : `Failed: ${e.message}`;
          }
      }
      dlBusy = false;
      dlList.querySelectorAll('input[type=checkbox]').forEach(cb => { cb.checked = dlSelected.has(cb.value); });
      updateDlCount();
      const sum = document.createElement('div'); sum.className = 'dl-summary';
      sum.textContent = done === rows.length ? `All ${done} book${done === 1 ? '' : 's'} downloaded. Check your Downloads folder.` : `${done} of ${rows.length} downloaded. You can try the failed ones again.`;
      dlProgress.prepend(sum);
  });
  
  const readerModal           = document.getElementById('readerModal');
  const modalImage            = document.getElementById('modalImage');
  const closeModalBtn         = document.getElementById('closeModalBtn');
  const prevBookPage          = document.getElementById('prevBookPage');
  const nextBookPage          = document.getElementById('nextBookPage');
  const modalCaption          = document.getElementById('modalCaption');
  const modalDocTitle         = document.getElementById('modalDocTitle');
  const modalHighlightOverlay = document.getElementById('modalHighlightOverlay');
  
  const btnReadMode           = document.getElementById('btnReadMode');
  const btnCopyText           = document.getElementById('btnCopyText');
  const copyMsg               = document.getElementById('copyMsg');
  
  const btnSuggestEdit        = document.getElementById('btnSuggestEdit');
  const btnCancelEdit         = document.getElementById('btnCancelEdit');
  const btnSubmitEdit         = document.getElementById('btnSubmitEdit');
  
  const rmRightContent        = document.getElementById('rmRightContent');
  const rmLoading             = document.getElementById('rmLoading');
  const rmError               = document.getElementById('rmError');
  const rmReadContainer       = document.getElementById('rmReadContainer');
  const rmEditContainer       = document.getElementById('rmEditContainer');
  
  const rmLeftPane            = document.querySelector('.rm-left-pane');

  // Phones show one side of the reader at a time, full size: the scanned page or its text.
  // The choice is remembered for the visit. Wide screens show both and ignore this.
  const rmViewButtons = document.querySelectorAll('.rm-view-switch button');
  function setReaderView(view) {
      readerModal.classList.toggle('rm-show-page', view === 'page');
      readerModal.classList.toggle('rm-show-text', view !== 'page');
      rmViewButtons.forEach(b => {
          const on = b.dataset.view === view;
          b.classList.toggle('active', on);
          b.setAttribute('aria-selected', on ? 'true' : 'false');
      });
      sessionStorage.setItem('readerView', view);
  }
  rmViewButtons.forEach(b => b.addEventListener('click', () => setReaderView(b.dataset.view)));
  setReaderView(sessionStorage.getItem('readerView') === 'page' ? 'page' : 'text');

  let currentReaderUrl='';
  let currentOriginalImageUrl='';
  let resultViewId = 0;   // increases each time a different search result is shown
  let readerViewId = 0;   // increases each time the reader opens or turns a page
  
  leftImageContainer.addEventListener('click',()=>{
    if(!leftImage.src||leftImageContainer.style.display==='none') return;
    currentReaderUrl = currentOriginalImageUrl || leftImage.src;
    openModal(currentReaderUrl);
  });
  closeModalBtn.addEventListener('click',()=> {
      readerModal.classList.remove('open');
      sessionStorage.removeItem('readerUrl');
  });
  readerModal.addEventListener('click',e=>{ 
      if(e.target===readerModal) {
          readerModal.classList.remove('open');
          sessionStorage.removeItem('readerUrl');
      }
  });
  
  document.addEventListener('keydown', e => {
    if(aboutModal.classList.contains('open')){ if(e.key==='Escape') aboutModal.classList.remove('open'); return; }
    if(downloadsModal.classList.contains('open')){ if(e.key==='Escape') closeDownloads(); return; }
    if(!readerModal.classList.contains('open')) return;
    
    if(e.key==='Escape') {
        readerModal.classList.remove('open');
        sessionStorage.removeItem('readerUrl');
        return;
    }
    
    if(e.target.isContentEditable || e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA') return;
    
    if(e.key==='ArrowLeft')  turnBookPage(-1);
    if(e.key==='ArrowRight') turnBookPage(1);
  });
  
  function openModal(url){
    const { bookId, page } = parseReaderUrl(url);
    if (!page) return;
    const viewId = ++readerViewId;          // anything that finishes for an older view is ignored
    url = pageImageUrl(bookId, page);
    currentReaderUrl = url;
    sessionStorage.setItem('readerUrl', url);
    readerModal.classList.add('open');

    modalCaption.textContent = `PAGE ${page}`;
    modalDocTitle.textContent = bookId || 'Document Reader';
    cancelUnwantedDownloads(bookId, page);

    // Fade the previous picture right down under a loading bar. The new picture is only shown once
    // its text has arrived as well, so the scan and the text always show the same page.
    showPageLoader(rmLeftPane, modalImage, `Loading page ${page}…`);
    rmLeftPane.scrollTop = 0;   // phones scroll the scan: start each page at its top
    if (modalHighlightOverlay) modalHighlightOverlay.textContent = '';
    Promise.all([fetchPageImage(bookId, page), fetchPageText(bookId, page)]).then(([r]) => {
        if (viewId !== readerViewId) return;
        hidePageLoader(rmLeftPane, modalImage);
        if (r.ok) {
            modalImage.src = r.objectUrl;
        } else {
            modalImage.removeAttribute('src');
            if (modalHighlightOverlay) modalHighlightOverlay.innerHTML = '<div style="color:#ff6b6b; text-align:center; padding-top:40%;">Page image not available</div>';
        }
    });
    loadDigitalPage(bookId, `page_${page}.jpg`, viewId);

    // Know where the book ends, and fetch the neighbouring pages in the background
    fetchPageCount(bookId).then(count => {
        if (viewId !== readerViewId) return;
        prevBookPage.disabled = page <= 1;
        nextBookPage.disabled = !!count && page >= count;
        for (const p of [page + 1, page - 1]) {
            if (p >= 1 && (!count || p <= count)) { fetchPageImage(bookId, p); fetchPageText(bookId, p); }
        }
    });
  }

  async function turnBookPage(dir){
    const { bookId, page } = parseReaderUrl(currentReaderUrl);
    if (!page) return;
    const pg = page + dir;
    if (pg < 1) return;
    const count = await Promise.race([fetchPageCount(bookId), new Promise(r => setTimeout(() => r(null), 300))]);
    if (count && pg > count) {
        showReaderNotice(`This is the last page (${count}).`);
        return;
    }
    if (parseReaderUrl(currentReaderUrl).page !== page) return;  // another turn happened while waiting
    openModal(pageImageUrl(bookId, pg));
  }

  function showReaderNotice(text) {
    copyMsg.textContent = text;
    copyMsg.style.display = 'inline-block';
    clearTimeout(showReaderNotice.timer);
    showReaderNotice.timer = setTimeout(() => { copyMsg.style.display = 'none'; }, 2000);
  }
  prevBookPage.addEventListener('click',()=>turnBookPage(-1));
  nextBookPage.addEventListener('click',()=>turnBookPage(1));

  // Touch screens: swipe the page or the text left or right to turn pages.
  // Only a clearly sideways swipe counts, so scrolling and pinch-zoom still work.
  const rmSplit = document.querySelector('.rm-split-container');
  let swipeStart = null;
  rmSplit.addEventListener('touchstart', e => {
      // Not while a correction is being typed: a sideways drag there selects text, and turning the page would lose it
      const editing = rmEditContainer.getAttribute('contenteditable') === 'true';
      swipeStart = !editing && e.touches.length === 1 ? { x: e.touches[0].clientX, y: e.touches[0].clientY } : null;
  }, { passive: true });
  rmSplit.addEventListener('touchend', e => {
      if (!swipeStart || e.changedTouches.length !== 1) return;
      const dx = e.changedTouches[0].clientX - swipeStart.x;
      const dy = e.changedTouches[0].clientY - swipeStart.y;
      swipeStart = null;
      if (Math.abs(dx) > 50 && Math.abs(dx) > Math.abs(dy) * 1.5) turnBookPage(dx < 0 ? 1 : -1);
  }, { passive: true });
  
  function parseOCRData(data) {
    let words = data.filter(w => w.word.trim() !== '');
    if (!words.length) return { paragraphs: [], medH: 15 };
    const heights = words.map(w => w.height).sort((a, b) => a - b);
    const medH = heights[Math.floor(heights.length / 2)] || 15;
    const widths = words.map(w => w.width).sort((a, b) => a - b);
    const medW = widths[Math.floor(widths.length / 2)] || medH;
    words.sort((a, b) => a.top - b.top || a.left - b.left);
    
    const isShortToken = w => /^[0-9ivxlcdm]{1,3}[.)]?$/i.test(w.word.trim());
    let cleanWords = [];
    for (let i = 0; i < words.length; i++) {
        const w = words[i];
        if (!isShortToken(w)) { cleanWords.push(w); continue; }
        let nearestGap = Infinity;
        for (let j = 0; j < words.length; j++) {
            if (j === i) continue;
            const other = words[j];
            if (Math.abs(other.top - w.top) > medH * 0.6) continue;
            const gap = other.left > w.left
                ? other.left - (w.left + w.width)
                : w.left - (other.left + other.width);
            if (gap >= 0 && gap < nearestGap) nearestGap = gap;
        }
        const isIsolated = nearestGap === Infinity || nearestGap > medW * 2.5;
        if (isIsolated) continue; 
        cleanWords.push(w);
    }
    if (!cleanWords.length) cleanWords = words;
    
    let lines = [];
    let currentLine = [];
    let anchorTop = null;
    cleanWords.forEach(w => {
        if (anchorTop === null || Math.abs(w.top - anchorTop) <= medH * 0.5) {
            currentLine.push(w);
            if (anchorTop === null) anchorTop = w.top;
        } else {
            lines.push(currentLine);
            currentLine = [w];
            anchorTop = w.top;
        }
    });
    if (currentLine.length) lines.push(currentLine);
    lines.forEach(line => line.sort((a, b) => a.left - b.left));
    lines.sort((a, b) => Math.min(...a.map(w => w.top)) - Math.min(...b.map(w => w.top)));
    
    let lineMetrics = lines.map(line => ({
        words: line,
        top: Math.min(...line.map(w => w.top)),
        left: Math.min(...line.map(w => w.left)),
        right: Math.max(...line.map(w => w.left + w.width)),
        wordCount: line.length
    }));
    
    const bodyLines = lineMetrics.filter(l => l.wordCount > 2);
    const referenceLines = bodyLines.length ? bodyLines : lineMetrics;
    const lefts = referenceLines.map(l => l.left).sort((a, b) => a - b);
    const stdLeftMargin = lefts[Math.floor(lefts.length / 2)] || 0;
    const rights = referenceLines.map(l => l.right).sort((a, b) => a - b);
    const stdRightMargin = rights[Math.floor(rights.length * 0.9)] || 0;
    
    let paragraphs = [];
    let currPara = [];
    for (let i = 0; i < lineMetrics.length; i++) {
        const line = lineMetrics[i];
        currPara.push(...line.words);
        let forceBreak = false;
        if (i < lineMetrics.length - 1) {
            const nextLine = lineMetrics[i + 1];
            const topDiff = nextLine.top - line.top;
            const indentX = nextLine.left - stdLeftMargin;
            const shortfall = stdRightMargin - line.right;
            if (topDiff > medH * 1.5) forceBreak = true;
            else if (indentX > medH * 1.5) forceBreak = true;
            else if (shortfall > medH * 1.5) forceBreak = true;
        }
        if (i === lineMetrics.length - 1 || forceBreak) {
            paragraphs.push(currPara);
            currPara = [];
        }
    }
    return { paragraphs, medH };
  }
  
  window.loadDigitalPage = async function(bookId, fileName, viewId = readerViewId) {
    rmLoading.style.display = 'block';
    rmError.style.display = 'none';
    rmReadContainer.style.display = 'none';
    exitEditMode();

    rmReadContainer.innerHTML = '';
    currentDigitalData = null;

    const match = fileName.match(/\d+/);
    if(!match) return showErrorState();

    try {
      // Waits for the picture too, so the text never shows one page while the scan still shows another
      const [r] = await Promise.all([fetchPageText(bookId, match[0]), fetchPageImage(bookId, parseInt(match[0], 10))]);
      if (viewId !== readerViewId) return;   // the reader has moved to another page meanwhile
      if (!r.ok) return showErrorState();
      const data = r.data;
      currentDigitalData = data;
      rmLoading.style.display = 'none';
      
      activateReadMode();
      
      if(modalImage.complete) drawHL(modalImage, currentDigitalData, modalHighlightOverlay);
      else modalImage.onload = () => drawHL(modalImage, currentDigitalData, modalHighlightOverlay);
    } catch(e) {
      if (viewId === readerViewId) showErrorState();
    }
  }

  function showErrorState() {
    rmLoading.style.display = 'none';
    rmError.textContent = "Page text not available for this page.";
    rmError.style.display = 'block';
  }
  
  // --- SEARCH HIGHLIGHTING (shared by original OCR pages and admin-corrected pages) ---
  // Letters and digits of any language count, so Urdu search words highlight too.
  const cleanToken = s => String(s).toLowerCase().replace(/[^\p{L}\p{N}]/gu, '');

  // Which words (by position) to highlight: one search word = every word containing it;
  // several = the words in order, allowing up to 3 stray OCR fragments in between.
  function findHighlightIndices(cleanWords, query) {
    const highlighted = new Set();
    const qWords = String(query || '').trim().split(/\s+/).map(cleanToken).filter(Boolean);
    if (qWords.length === 1) {
        cleanWords.forEach((w, idx) => { if (w.includes(qWords[0])) highlighted.add(idx); });
    } else if (qWords.length > 1) {
        const MAX_ARTIFACT_SKIP = 3;
        for (let start = 0; start < cleanWords.length; start++) {
            if (!cleanWords[start].includes(qWords[0])) continue;
            let qi = 1, lastMatchIdx = start, cursor = start + 1;
            while (qi < qWords.length && cursor < cleanWords.length) {
                const tokenClean = cleanWords[cursor];
                if (!tokenClean && cursor - lastMatchIdx <= MAX_ARTIFACT_SKIP) { cursor++; continue; }
                if (tokenClean && (tokenClean.includes(qWords[qi]) || qWords[qi].includes(tokenClean))) {
                    lastMatchIdx = cursor; qi++; cursor++;
                } else if (cursor - lastMatchIdx <= MAX_ARTIFACT_SKIP) {
                    cursor++;
                } else break;
            }
            if (qi >= qWords.length) {
                for (let k = start; k <= lastMatchIdx; k++) highlighted.add(k);
                start = lastMatchIdx;
            }
        }
    }
    return highlighted;
  }

  // Highlight inside already-rendered HTML (corrected pages) without changing its bold or paragraphs:
  // each matching word is wrapped in place in a <span class="highlight-word">.
  function highlightInElement(container, query) {
    if (!String(query || '').trim()) return;
    const tokens = [];
    const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
        const node = walker.currentNode;
        const re = /\S+/g; let m;
        while ((m = re.exec(node.nodeValue))) tokens.push({ node, start: m.index, end: m.index + m[0].length });
    }
    const hits = findHighlightIndices(tokens.map(t => cleanToken(t.node.nodeValue.slice(t.start, t.end))), query);
    const byNode = new Map();
    hits.forEach(i => { const t = tokens[i]; if (!byNode.has(t.node)) byNode.set(t.node, []); byNode.get(t.node).push(t); });
    byNode.forEach((list, node) => {
        list.sort((a, b) => b.start - a.start);   // from the end, so earlier offsets stay valid
        for (const t of list) {
            node.splitText(t.end);                  // text after the word stays in a new node
            const word = node.splitText(t.start);   // the word itself
            const span = document.createElement('span');
            span.className = 'highlight-word';
            word.parentNode.replaceChild(span, word);
            span.appendChild(word);
        }
    });
  }

  function renderFormattedDocument(container, paragraphs, medH, disableHighlight) {
    container.innerHTML = '';
    const docWrapper = document.createElement('div');
    docWrapper.style.fontFamily = "'Playfair Display', serif";
    docWrapper.style.fontSize = '1.1rem';
    docWrapper.style.lineHeight = '1.7';
    docWrapper.style.color = 'var(--ink-2)';
    docWrapper.style.textAlign = 'left';
    
    const flat = [];
    paragraphs.forEach((para, pIdx) => {
        para.forEach((line, lIdx) => {
            const words = line.word.trim().split(/\s+/);
            words.forEach((word, wIdx) => { flat.push({ pIdx, lIdx, wIdx, word: word }); });
        });
    });
    
    const highlighted = disableHighlight ? new Set()
        : findHighlightIndices(flat.map(entry => cleanToken(entry.word)), currentSearchQuery);
    
    let flatCursor = 0;
    paragraphs.forEach(para => {
        const pEl = document.createElement('p');
        pEl.style.marginBottom = '1.2rem';
        para.forEach((line, lIdx) => {
            const words = line.word.trim().split(/\s+/);
            words.forEach((w, wIdx) => {
                const isHighlighted = highlighted.has(flatCursor);
                const span = document.createElement('span');
                span.textContent = w;
                if (isHighlighted) span.className = 'highlight-word';
                pEl.appendChild(span);
                if (wIdx < words.length - 1) pEl.appendChild(document.createTextNode(' '));
                flatCursor++;
            });
            if (lIdx < para.length - 1) pEl.appendChild(document.createTextNode(' '));
        });
        docWrapper.appendChild(pEl);
    });
    container.appendChild(docWrapper);
  }
  
  function activateReadMode() {
    rmReadContainer.style.display = 'block';
    const rmBody = document.querySelector('.rm-body');
    if (rmBody) rmBody.style.alignItems = 'stretch';
    rmRightContent.style.cssText = 'flex: 1; padding: 2rem; overflow-y: auto; overflow-x: auto; height: 100%; display: block;';    rmReadContainer.style.cssText = 'display: block; width: 100%; max-width: 680px; margin: 0 auto; padding-bottom: 4rem;';
    rmReadContainer.className = '';
    if (!currentDigitalData) return;
    if (currentDigitalData.length === 0) {
        // A real page of the book with nothing for OCR to read: a blank page, a cover, a stamp or a picture
        rmReadContainer.innerHTML = '';
        const note = document.createElement('div');
        note.className = 'rm-blank-note';
        note.innerHTML = '<strong>No text on this page</strong><span>The scan has no words the system could read. It may be a blank page, a cover, a stamp or a picture. If it does contain text, you can type it in with Suggest Edit.</span>';
        rmReadContainer.appendChild(note);
    } else if (currentDigitalData.length === 1 && currentDigitalData[0].left === 0) {
        setSafeHTML(rmReadContainer, currentDigitalData[0].word);
        highlightInElement(rmReadContainer, currentSearchQuery);   // corrected pages highlight the search too

        // FIX: Force the Digital Reader to become an identical padded clone of the Edit Box!
        rmReadContainer.className = "rm-edit-container";
        
        // Wipe out conflicting inline styles and ensure it stays visible
        rmReadContainer.style.cssText = "display: block; white-space: normal;";
    } else {
        const { paragraphs, medH } = parseOCRData(currentDigitalData);
        renderFormattedDocument(rmReadContainer, paragraphs, medH);
    }
    rmRightContent.scrollTop = 0;
  }
  
  btnCopyText.addEventListener('click', async () => {
    if (!currentDigitalData || currentDigitalData.length === 0) {
      showCopyMsg("No text to copy."); return;
    }
    let fullText = "";
    if (currentDigitalData.length === 1 && currentDigitalData[0].left === 0) {
        fullText = htmlToText(currentDigitalData[0].word);
    } else {
        const { paragraphs } = parseOCRData(currentDigitalData);
        fullText = paragraphs.map(para => para.map(line => line.word).join(' ')).join('\n\n');
    }
    try {
      if (typeof navigator.clipboard === 'undefined') throw new Error();
      await navigator.clipboard.writeText(fullText);
      showCopyMsg("Copied!");
    } catch (err) {
      const ta = document.createElement('textarea');
      ta.value = fullText;
      ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select();
      try { document.execCommand('copy'); showCopyMsg("Copied!"); }
      catch (e) { showCopyMsg("Copy failed."); }
      document.body.removeChild(ta);
    }
  });
  
  function showCopyMsg(msg) {
    copyMsg.textContent = msg;
    copyMsg.style.display = 'inline-block';
    setTimeout(() => copyMsg.style.display = 'none', 1500);
  }

  function enterEditMode() {
    if (!currentDigitalData) return;
    btnReadMode.style.display = 'none';
    btnCopyText.style.display = 'none';
    btnSuggestEdit.style.display = 'none';
    btnCancelEdit.style.display = 'block';
    btnSubmitEdit.style.display = 'block';
    rmReadContainer.style.display = 'none';
    rmEditContainer.style.display = 'block';
    rmEditContainer.setAttribute('contenteditable', 'true');
    if (currentDigitalData.length === 0) {
        rmEditContainer.innerHTML = '<p><br></p>';   // a page without text: start from an empty paragraph
    } else if (currentDigitalData.length === 1 && currentDigitalData[0].left === 0) {
        setSafeHTML(rmEditContainer, currentDigitalData[0].word);
    } else {
        const { paragraphs } = parseOCRData(currentDigitalData);
        const fullText = paragraphs.map(para => para.map(line => line.word).join(' ')).join('\n\n');
        rmEditContainer.innerHTML = fullText.split('\n\n').map(p => `<p>${escapeHTML(p)}</p>`).join('');
    }
    rmEditContainer.focus();
  }
  
  function exitEditMode() {
    btnReadMode.style.display = 'block';
    btnCopyText.style.display = 'block';
    btnSuggestEdit.style.display = 'block';
    btnCancelEdit.style.display = 'none';
    btnSubmitEdit.style.display = 'none';
    rmEditContainer.style.display = 'none';
    rmEditContainer.setAttribute('contenteditable', 'false');
    rmEditContainer.innerHTML = '';
    activateReadMode();
  }
  
  btnSuggestEdit.addEventListener('click', enterEditMode);
  btnCancelEdit.addEventListener('click', exitEditMode);
  
  btnSubmitEdit.addEventListener('click', async () => {
    btnSubmitEdit.disabled = true;
    btnSubmitEdit.textContent = "Submitting...";
    // Use the real API URL (currentReaderUrl), not the blob URL in modalImage.src
    const pageMatch = currentReaderUrl.match(/page_(\d+)/);
    const pageNumStr = pageMatch ? pageMatch[1] : '';
    const urlParts = currentReaderUrl.split('/');
    // book_id is the second-to-last part of the path in the real URL
    const bookId = decodeURIComponent(urlParts[urlParts.length - 2]) || metaBookTitle.textContent;
    const richHTML = rmEditContainer.innerHTML;
    
    const payload = { book_id: bookId, page_number: pageNumStr, suggested_text: richHTML };
    try {
        const res = await fetch(API_BASE_URL + '/api/edits/suggest', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        if(res.ok) {
            window.showCustomAlert('Thank you! Your correction has been submitted for admin review.');
            exitEditMode();
        } else {
            const data = await res.json().catch(() => ({}));
            const reason = typeof data.detail === 'string' ? data.detail : '';
            window.showCustomAlert(reason ? `Could not submit the correction: ${reason}` : 'Failed to submit edit.');
        }
    } catch (err) {
        window.showCustomAlert('Network error. Failed to connect to server.');
    } finally {
        btnSubmitEdit.disabled = false;
        btnSubmitEdit.textContent = 'Submit Edit';
    }
  });

  const adminLoginModal = document.getElementById('adminLoginModal');
  const adminPanel = document.getElementById('adminPanel');
  const closeAdminLoginBtn = document.getElementById('closeAdminLoginBtn');
  const closeAdminPanelBtn = document.getElementById('closeAdminPanelBtn');
  const adminUsername = document.getElementById('adminUsername');
  const adminPassword = document.getElementById('adminPassword');
  const doLoginBtn = document.getElementById('doLoginBtn');
  const adminLoginError = document.getElementById('adminLoginError');
  const tempSignOutBtn = document.getElementById('tempSignOutBtn');
  const openAdminBtn = document.getElementById('openAdminBtn');
  const btnChangeCreds = document.getElementById('btnChangeCreds');
  const adminCredsModal = document.getElementById('adminCredsModal');
  const closeAdminCredsBtn = document.getElementById('closeAdminCredsBtn');
  const newAdminUsername = document.getElementById('newAdminUsername');
  const newAdminPassword = document.getElementById('newAdminPassword');
  const currentAdminPassword = document.getElementById('currentAdminPassword');
  const doUpdateCredsBtn = document.getElementById('doUpdateCredsBtn');
  const adminCredsMessage = document.getElementById('adminCredsMessage');

  const pdfBookId = document.getElementById('pdfBookId');
  const pdfFileInput = document.getElementById('pdfFileInput');
  const btnUploadPdf = document.getElementById('btnUploadPdf');
  const btnCancelPdf = document.getElementById('btnCancelPdf');
  const pdfTracker = document.getElementById('pdfTracker');
  const pdfStatusMsg = document.getElementById('pdfStatusMsg');
  const pdfStatusPct = document.getElementById('pdfStatusPct');
  const pdfProgressBar = document.getElementById('pdfProgressBar');
  let pdfStatusInterval = null;

  const navReviewEdits = document.getElementById('navReviewEdits');
  const navManageCatalog = document.getElementById('navManageCatalog');
  const adminReviewSection = document.getElementById('adminReviewSection');
  const adminManageSection = document.getElementById('adminManageSection');
  
  navReviewEdits.addEventListener('click', () => {
      sessionStorage.setItem('adminTab', 'review');
      navReviewEdits.classList.add('active');
      navManageCatalog.classList.remove('active');
      adminReviewSection.style.display = 'flex';
      adminManageSection.style.display = 'none';
  });
  navManageCatalog.addEventListener('click', () => {
      sessionStorage.setItem('adminTab', 'catalog');
      navManageCatalog.classList.add('active');
      navReviewEdits.classList.remove('active');
      adminManageSection.style.display = 'flex';
      adminReviewSection.style.display = 'none';
  });

  const adminQueueList = document.getElementById('adminQueueList');
  const adminToolbar = document.getElementById('adminToolbar');
  const adminPlaceholderText = document.getElementById('adminPlaceholderText');
  const adminViewImage = document.getElementById('adminViewImage');
  const adminViewOld = document.getElementById('adminViewOld');
  const adminViewNew = document.getElementById('adminViewNew');
  
  const tabViewImage = document.getElementById('tabViewImage');
  const tabViewCompare = document.getElementById('tabViewCompare');
  const adminCompare = document.getElementById('adminCompare');
  const adminCompareSummary = document.getElementById('adminCompareSummary');
  const tabViewPreview = document.getElementById('tabViewPreview');
  const adminViewPreview = document.getElementById('adminViewPreview');
  
  const btnApproveEdit = document.getElementById('btnApproveEdit');
  const btnRejectEdit = document.getElementById('btnRejectEdit');
  
  let activeEditData = null;
  closeAdminLoginBtn.addEventListener('click', () => adminLoginModal.classList.remove('open'));
  closeAdminPanelBtn.addEventListener('click', () => {
      sessionStorage.setItem('adminOpen', 'false');
      adminPanel.classList.remove('open');
  });
  tempSignOutBtn.addEventListener('click', () => {
    // Stop any active upload polling before signing out
    if (pdfStatusInterval) {
        clearInterval(pdfStatusInterval);
        pdfStatusInterval = null;
    }
    // End the session on the server too, so a copied token stops working (best effort)
    const oldToken = sessionStorage.getItem('adminToken');
    if (oldToken) {
        fetch(API_BASE_URL + '/admin/logout', { method: 'POST', headers: { 'Authorization': `Bearer ${oldToken}`, ...NGROK_HEADERS } }).catch(() => {});
    }
    sessionStorage.removeItem('adminToken');
    sessionStorage.removeItem('mustChangePassword');
    sessionStorage.setItem('adminOpen', 'false');
    adminPanel.classList.remove('open');
  });

  openAdminBtn.addEventListener('click', openAdminPanel);

  // Logged in with a default or generated password: only the password change is allowed until it is done
  function promptPasswordChange() {
      sessionStorage.setItem('mustChangePassword', 'true');
      adminPanel.classList.remove('open');
      adminCredsModal.classList.add('open');
      currentAdminPassword.value = '';
      newAdminUsername.value = '';
      newAdminPassword.value = '';
      adminCredsMessage.textContent = 'For security, set a new password (at least 10 characters) before using the admin portal.';
      adminCredsMessage.style.color = 'var(--gold-2)';
      adminCredsMessage.style.display = 'block';
      currentAdminPassword.focus();
  }

  btnChangeCreds.addEventListener('click', () => {
      adminCredsModal.classList.add('open');
      currentAdminPassword.value = '';
      newAdminUsername.value = '';
      newAdminPassword.value = '';
      adminCredsMessage.style.display = 'none';
  });
  closeAdminCredsBtn.addEventListener('click', () => adminCredsModal.classList.remove('open'));
  doUpdateCredsBtn.addEventListener('click', async () => {
      const currentPassword = currentAdminPassword.value;
      const newUsername = newAdminUsername.value.trim();
      const newPassword = newAdminPassword.value;
      if (!currentPassword || !newUsername || !newPassword) {
          adminCredsMessage.textContent = "All three fields are required.";
          adminCredsMessage.style.color = "#ff6b6b";
          adminCredsMessage.style.display = 'block';
          return;
      }
      if (newPassword.length < 10) {
          adminCredsMessage.textContent = "Password must be at least 10 characters.";
          adminCredsMessage.style.color = "#ff6b6b";
          adminCredsMessage.style.display = 'block';
          return;
      }
      doUpdateCredsBtn.disabled = true;
      doUpdateCredsBtn.textContent = 'Updating...';
      const token = sessionStorage.getItem('adminToken');
      
      try {
          const res = await fetch(API_BASE_URL + '/admin/credentials/update', {
              method: 'POST',
              headers: { 
                  'Content-Type': 'application/json',
                  'Authorization': `Bearer ${token}`
              },
              body: JSON.stringify({ current_password: currentPassword, new_username: newUsername, new_password: newPassword })
          });
          const data = await res.json();
          if (res.ok) {
              adminCredsMessage.textContent = "Credentials updated! Please log in again.";
              adminCredsMessage.style.color = "#5fdd9d";
              adminCredsMessage.style.display = 'block';
              sessionStorage.removeItem('mustChangePassword');
              setTimeout(() => {
                  adminCredsModal.classList.remove('open');
                  sessionStorage.removeItem('adminToken');
                  adminPanel.classList.remove('open');
                  adminLoginModal.classList.add('open');
              }, 2000);
          } else {
              throw new Error(data.detail || 'Update failed');
          }
      } catch (err) {
          adminCredsMessage.textContent = err.message;
          adminCredsMessage.style.color = "#ff6b6b";
          adminCredsMessage.style.display = 'block';
      } finally {
          doUpdateCredsBtn.disabled = false;
          doUpdateCredsBtn.textContent = 'Update';
      }
  });

  function resetUploadUI() {
      sessionStorage.removeItem('activeUploadTitle'); // NEW: Clears memory when done
      btnUploadPdf.disabled = false;
      btnUploadPdf.textContent = 'Upload & Index';
      btnCancelPdf.style.display = 'none';
      btnCancelPdf.textContent = 'Cancel';
      btnCancelPdf.disabled = false;
      pdfBookId.value = '';
      pdfFileInput.value = '';
      setTimeout(() => { pdfTracker.style.display = 'none'; }, 5000);
  }

  btnUploadPdf.addEventListener('click', async () => {
    const bookId = pdfBookId.value.trim();
    const file = pdfFileInput.files[0];
    if (!bookId || !file) { window.showCustomAlert("Please enter a Book Title/ID and select a PDF file."); return; }
    if (!file.name.toLowerCase().endsWith('.pdf')) { window.showCustomAlert("Selected file must be a PDF."); return; }
    // Same limit as the server (MAX_UPLOAD_MB, 500 by default): say so before sending, because the
    // server cuts an oversized upload off early and the browser would only show a network error.
    const MAX_UPLOAD_MB = 500;
    if (file.size > MAX_UPLOAD_MB * 1024 * 1024) { window.showCustomAlert(`This PDF is larger than the ${MAX_UPLOAD_MB} MB limit.`); return; }
    const token = sessionStorage.getItem('adminToken');
    if (!token) { window.showCustomAlert("Admin session expired. Please log in again."); return; }
    
    const formData = new FormData();
    formData.append('book_id', bookId);
    formData.append('file', file);
    
    sessionStorage.setItem('activeUploadTitle', bookId); // NEW: Saves title to memory

    btnUploadPdf.disabled = true;
    btnUploadPdf.textContent = 'Processing...';
    btnCancelPdf.style.display = 'block';
    pdfTracker.style.display = 'flex';
    pdfStatusMsg.textContent = "Uploading securely to server...";
    pdfStatusMsg.style.color = "var(--gold)";
    pdfStatusPct.textContent = "0%";
    pdfProgressBar.style.width = "0%";
    pdfProgressBar.style.background = "linear-gradient(90deg, var(--gold-2), var(--gold-3))";
    
    try {
      const res = await fetch(API_BASE_URL + '/admin/upload-pdf', {
        method: 'POST',
        headers: { 
            'Authorization': `Bearer ${token}`,
            'ngrok-skip-browser-warning': 'true'
        },
        body: formData
      });
      if (res.ok) {
        startPdfStatusPolling();
      } else {
        const data = await res.json();
        throw new Error(data.detail || data.message || 'Upload failed');
      }
    } catch (err) {
      pdfStatusMsg.textContent = err.message;
      pdfStatusMsg.style.color = '#ff6b6b';
      resetUploadUI();
    }
  });
  async function checkActiveUpload() {
      const token = sessionStorage.getItem('adminToken');
      if (!token) return;
      try {
          const res = await fetch(API_BASE_URL + '/admin/upload-pdf/status', {
              headers: { 
                  'Authorization': `Bearer ${token}`,
                  'ngrok-skip-browser-warning': 'true'
              }
          });
          if (res.ok) {
              const data = await res.json();
              if (data.running) {
                  // NEW: Restore the title from memory and put it in the box
                  const savedTitle = sessionStorage.getItem('activeUploadTitle');
                  if (savedTitle) {
                      pdfBookId.value = savedTitle;
                  }

                  // Re-engage the UI and progress bar
                  btnUploadPdf.disabled = true;
                  btnUploadPdf.textContent = 'Processing...';
                  btnCancelPdf.style.display = 'block';
                  pdfTracker.style.display = 'flex';
                  pdfStatusMsg.style.color = "var(--gold)";
                  pdfStatusMsg.textContent = data.message;
                  pdfStatusPct.textContent = `${data.progress}%`;
                  pdfProgressBar.style.width = `${data.progress}%`;
                  pdfProgressBar.style.background = "linear-gradient(90deg, var(--gold-2), var(--gold-3))";
                  
                  // Restart the polling loop
                  startPdfStatusPolling();
              } else {
                  // Upload is NOT running — reset any stale/frozen UI from a previous session
                  resetUploadUI();
              }
          }
      } catch (e) {}
  }
  function startPdfStatusPolling() {
    if (pdfStatusInterval) clearInterval(pdfStatusInterval);
    
    pdfStatusInterval = setInterval(async () => {
      const token = sessionStorage.getItem('adminToken');
      if (!token) { clearInterval(pdfStatusInterval); return; }
      try {
        const res = await fetch(API_BASE_URL + '/admin/upload-pdf/status', {
          headers: { 
              'Authorization': `Bearer ${token}`,
              'ngrok-skip-browser-warning': 'true'
          }
        });
        if (res.ok) {
          const statusData = await res.json();
          pdfStatusMsg.textContent = statusData.message;
          pdfStatusPct.textContent = `${statusData.progress}%`;
          pdfProgressBar.style.width = `${statusData.progress}%`;
          
          if (!statusData.running) {
            clearInterval(pdfStatusInterval);
            if (statusData.message.includes('successfully') || statusData.progress === 100) {
                pdfProgressBar.style.width = "100%";
                pdfStatusPct.textContent = "100%";
                pdfStatusMsg.style.color = "#5fdd9d";
                pdfProgressBar.style.background = "#5fdd9d";
                resetUploadUI();
                // FIX: Instantly refresh the admin catalog without requiring a logout!
                loadAdminBooks(); 
            } else if (statusData.message.includes('cancelled')) {
                pdfStatusMsg.style.color = "#ff6b6b";
                pdfProgressBar.style.background = "#ff6b6b";
                resetUploadUI();
                loadAdminBooks();
            } else {
                pdfStatusMsg.style.color = "#ff6b6b";
                resetUploadUI();
            }
          }
        }
      } catch (e) { }
    }, 1500);
  }

  btnCancelPdf.addEventListener('click', async () => {
    const token = sessionStorage.getItem('adminToken');
    if (!token) return;
    btnCancelPdf.textContent = 'Killing process...';
    btnCancelPdf.disabled = true;
    pdfStatusMsg.textContent = "Sending termination signal...";
    try {
      await fetch(API_BASE_URL + '/admin/upload-pdf/cancel', {
        method: 'POST',
        headers: { 
            'Authorization': `Bearer ${token}`,
            'ngrok-skip-browser-warning': 'true'
        }
      });
      // Ensure polling is running to pick up the cancelled status and reset UI
      startPdfStatusPolling();
    } catch (err) {
      btnCancelPdf.textContent = 'Cancel';
      btnCancelPdf.disabled = false;
    }
  });

  document.addEventListener('keydown', e => {
    if (e.ctrlKey && e.shiftKey && e.key.toLowerCase() === 'a') {
      e.preventDefault(); openAdminPanel();
    }
  });
  
  function openAdminPanel() {
    const token = sessionStorage.getItem('adminToken');
    if (token && sessionStorage.getItem('mustChangePassword') === 'true') {
        promptPasswordChange();
        return;
    }
    if (token) {
        sessionStorage.setItem('adminOpen', 'true');
        
        // THIS IS THE MISSING LINE THAT MAKES IT VISIBLE:
        adminPanel.classList.add('open'); 
        
        if (sessionStorage.getItem('adminTab') === 'catalog') {
            navManageCatalog.click();
        } else {
            navReviewEdits.click();
        }
        
        loadAdminBooks();
        loadPendingEdits();
        checkActiveUpload();
    } else { 
        adminLoginModal.classList.add('open'); 
        adminUsername.focus(); 
    }
  }
  
  doLoginBtn.addEventListener('click', loginAdmin);
  adminPassword.addEventListener('keypress', e => { if(e.key === 'Enter') loginAdmin(); });
  
  // --- Login lock: after too many wrong attempts the server refuses logins from this device for a while.
  // The time left counts down here, the Login button stays off until it ends, and it survives a reload.
  function loginLockedUntil() {
      return parseInt(sessionStorage.getItem('loginLockedUntil') || '0', 10);
  }
  function showLoginLock() {
      clearInterval(showLoginLock.timer);
      const tick = () => {
          const left = Math.ceil((loginLockedUntil() - Date.now()) / 1000);
          if (left <= 0) {
              clearInterval(showLoginLock.timer);
              sessionStorage.removeItem('loginLockedUntil');
              doLoginBtn.disabled = false;
              doLoginBtn.textContent = 'Login';
              adminLoginError.textContent = 'You can try logging in again now.';
              adminLoginError.style.display = 'block';
              return;
          }
          const mm = Math.floor(left / 60), ss = String(left % 60).padStart(2, '0');
          doLoginBtn.disabled = true;
          doLoginBtn.textContent = `Locked: ${mm}:${ss}`;
          adminLoginError.textContent = `Too many failed attempts. You can try again in ${mm}:${ss}.`;
          adminLoginError.style.display = 'block';
      };
      tick();
      showLoginLock.timer = setInterval(tick, 1000);
  }
  if (loginLockedUntil() > Date.now()) showLoginLock();

  async function loginAdmin() {
    const username = adminUsername.value.trim();
    const password = adminPassword.value;
    if (!username || !password) return;
    if (loginLockedUntil() > Date.now()) return showLoginLock();
    doLoginBtn.textContent = 'Authenticating...';
    doLoginBtn.disabled = true;
    adminLoginError.style.display = 'none';
    const formData = new URLSearchParams();
    formData.append('username', username);
    formData.append('password', password);

    try {
      const res = await fetch(API_BASE_URL + '/admin/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formData
      });
      const data = await res.json();
      if (res.status === 429 && data.retry_after) {
          adminPassword.value = '';
          sessionStorage.setItem('loginLockedUntil', String(Date.now() + data.retry_after * 1000));
          showLoginLock();
          return;
      }
      if (!res.ok) {
          let message = data.detail || 'Login failed';
          if (typeof data.attempts_left === 'number') {
              message += data.attempts_left === 1
                  ? ' 1 attempt left before login is locked for 15 minutes.'
                  : ` ${data.attempts_left} attempts left before login is locked for 15 minutes.`;
          }
          throw new Error(message);
      }
      sessionStorage.setItem('adminToken', data.access_token);
      adminLoginModal.classList.remove('open');
      adminUsername.value = ''; adminPassword.value = '';
      if (data.must_change_password) {
          promptPasswordChange();
          return;
      }
      sessionStorage.removeItem('mustChangePassword');
      adminPanel.classList.add('open');
      loadPendingEdits();
      loadAdminBooks();
      checkActiveUpload();
    } catch (err) {
      adminLoginError.textContent = (err instanceof TypeError) ? 'Cannot reach the archive server. Please try again.' : err.message;
      adminLoginError.style.display = 'block';
    } finally {
      if (loginLockedUntil() <= Date.now()) { doLoginBtn.textContent = 'Login'; doLoginBtn.disabled = false; }
    }
  }
  function handleSessionExpired() {
    sessionStorage.removeItem('adminToken');
    sessionStorage.removeItem('mustChangePassword');
    adminPanel.classList.remove('open');
    adminLoginModal.classList.add('open');
    adminLoginError.textContent = 'Security session expired. Please log in again.';
    adminLoginError.style.display = 'block';
}
  async function loadPendingEdits() {
      const token = sessionStorage.getItem('adminToken');
      if(!token) return;
      adminQueueList.innerHTML = '<div style="color:white; padding:1rem; font-size:0.8rem;">Loading queue...</div>';
      try {
          const res = await fetch(API_BASE_URL + '/admin/edits/pending', {
              headers: { 
                  'Authorization': `Bearer ${token}`,
                  'ngrok-skip-browser-warning': 'true'
              }
          });
          if (res.status === 401) return handleSessionExpired();
          if (!res.ok) throw new Error("Failed to fetch");
          const edits = await res.json();
          adminQueueList.innerHTML = '';
          if (edits.length === 0) {
              adminQueueList.innerHTML = '<div style="color: rgba(255,255,255,0.4); padding:1rem; font-size:0.8rem; text-align:center;">No pending edits.</div>';
              return;
          }
          edits.forEach(edit => {
              const div = document.createElement('div');
              div.className = 'admin-queue-item';
              const formattedDate = new Date(edit.timestamp).toLocaleString();
              // Built with textContent: book_id and page_number come from anonymous visitors
              const title = document.createElement('div');
              title.className = 'aq-title';
              title.textContent = `Page ${edit.page_number}`;
              const book = document.createElement('div');
              book.className = 'aq-sub';
              book.textContent = String(edit.book_id).replace(/_/g, ' ');
              const when = document.createElement('div');
              when.className = 'aq-sub';
              when.style.marginTop = '4px';
              when.style.color = 'var(--gold)';
              when.textContent = formattedDate;
              div.append(title, book, when);
              div.onclick = () => selectEdit(edit, div);
              adminQueueList.appendChild(div);
          });
      } catch (err) {
          adminQueueList.innerHTML = '<div style="color: #ff6b6b; padding:1rem; font-size:0.8rem;">Error loading queue.</div>';
      }
  }
  
  // --- Admin review: current text and suggested text side by side, with the changed words marked ---
  // Paragraphs of an approved correction (HTML) or of a page read by OCR, as plain strings
  function htmlToParagraphs(html) {
      const holder = document.createElement('div');
      setSafeHTML(holder, html);
      holder.querySelectorAll('br').forEach(br => br.replaceWith('\n'));
      holder.querySelectorAll('p, div, li, h1, h2, h3, h4, h5, h6, blockquote, tr').forEach(el => el.append('\n\n'));
      return holder.textContent.split(/\n\s*\n/).map(t => t.replace(/\s+/g, ' ').trim()).filter(Boolean);
  }
  function pageDataToParagraphs(data) {
      if (!data || !data.length) return [];
      if (data.length === 1 && data[0].left === 0) return htmlToParagraphs(data[0].word);
      return parseOCRData(data).paragraphs.map(para => para.map(w => w.word.trim()).join(' ')).filter(Boolean);
  }
  const PARA = '\u2029';   // stands for a paragraph break among the words
  function paragraphsToTokens(paragraphs) {
      const tokens = [];
      paragraphs.forEach((p, i) => { if (i) tokens.push(PARA); tokens.push(...p.split(/\s+/).filter(Boolean)); });
      return tokens;
  }
  // Word-level difference (longest common subsequence). Returns [{type: 'same'|'del'|'add', tok}]
  function diffWords(a, b) {
      const n = a.length, m = b.length;
      if (n * m > 4000000) return null;   // far longer than any page: skip the marking
      const w = m + 1, L = new Uint32Array((n + 1) * w);
      for (let i = n - 1; i >= 0; i--)
          for (let j = m - 1; j >= 0; j--)
              L[i * w + j] = a[i] === b[j] ? L[(i + 1) * w + j + 1] + 1 : Math.max(L[(i + 1) * w + j], L[i * w + j + 1]);
      const ops = [];
      let i = 0, j = 0;
      while (i < n && j < m) {
          if (a[i] === b[j]) { ops.push({ type: 'same', tok: a[i] }); i++; j++; }
          else if (L[(i + 1) * w + j] >= L[i * w + j + 1]) ops.push({ type: 'del', tok: a[i++] });
          else ops.push({ type: 'add', tok: b[j++] });
      }
      while (i < n) ops.push({ type: 'del', tok: a[i++] });
      while (j < m) ops.push({ type: 'add', tok: b[j++] });
      return ops;
  }
  // Writes one side of the comparison: words in paragraphs, changed runs wrapped in a marked span
  function renderDiffSide(container, ops, markType) {
      container.innerHTML = '';
      let p = document.createElement('p'), run = null, runType = null;
      const flush = () => { run = null; runType = null; };
      ops.forEach(op => {
          if (op.type !== 'same' && op.type !== markType) return;   // the other side's change
          if (op.tok === PARA) { if (p.childNodes.length) container.appendChild(p); p = document.createElement('p'); flush(); return; }
          const type = op.type === 'same' ? 'same' : markType;
          if (p.childNodes.length) (run && runType === type ? run : p).appendChild(document.createTextNode(' '));
          if (!run || runType !== type) {
              run = type === 'same' ? document.createElement('span') : document.createElement(markType === 'del' ? 'del' : 'ins');
              if (type !== 'same') run.className = 'diff-' + markType;
              runType = type;
              p.appendChild(run);
          }
          run.appendChild(document.createTextNode(op.tok));
      });
      if (p.childNodes.length) container.appendChild(p);
  }

  async function selectEdit(edit, uiElement) {
      activeEditData = edit;
      document.querySelectorAll('.admin-queue-item').forEach(el => el.classList.remove('active'));
      if(uiElement) uiElement.classList.add('active');
      adminToolbar.style.opacity = '1';
      adminToolbar.style.pointerEvents = 'auto';
      adminPlaceholderText.style.display = 'none';
      const adminViewId = selectEdit.viewId = (selectEdit.viewId || 0) + 1;
      adminViewImage.removeAttribute('src');
      fetchPageImage(edit.book_id, parseInt(edit.page_number, 10)).then(r => {
          if (adminViewId === selectEdit.viewId && r.ok) adminViewImage.src = r.objectUrl;  // ignore a slow image for a previously clicked edit
      });

      // Suggested text is untrusted: it is only ever read through the allowlist (setSafeHTML) or as text
      setSafeHTML(adminViewPreview, edit.suggested_text);
      adminViewOld.innerHTML = '<p class="ac-wait">Loading current text…</p>';
      adminViewNew.innerHTML = '';
      adminCompareSummary.textContent = '';
      switchAdminTab('compare');

      let oldParagraphs = null;
      try {
          const res = await fetch(`${API_BASE_URL}/api/page/${encodeURIComponent(edit.book_id)}/${encodeURIComponent(edit.page_number)}`, {
              headers: { 'ngrok-skip-browser-warning': 'true' }
          });
          if (res.ok) oldParagraphs = pageDataToParagraphs(await res.json());
      } catch (e) { /* reported below */ }
      if (adminViewId !== selectEdit.viewId) return;   // another suggestion was clicked meanwhile

      const newParagraphs = htmlToParagraphs(edit.suggested_text);
      if (oldParagraphs === null) {
          adminViewOld.innerHTML = '<p class="ac-error">Could not load the current text of this page. Try selecting the suggestion again.</p>';
          renderDiffSide(adminViewNew, paragraphsToTokens(newParagraphs).map(tok => ({ type: 'same', tok })), 'add');
          return;
      }
      const ops = diffWords(paragraphsToTokens(oldParagraphs), paragraphsToTokens(newParagraphs));
      if (!ops) {
          renderDiffSide(adminViewOld, paragraphsToTokens(oldParagraphs).map(tok => ({ type: 'same', tok })), 'del');
          renderDiffSide(adminViewNew, paragraphsToTokens(newParagraphs).map(tok => ({ type: 'same', tok })), 'add');
          adminCompareSummary.textContent = 'This page is too long to mark the changed words.';
          return;
      }
      if (!oldParagraphs.length) adminViewOld.innerHTML = '<p class="ac-wait">This page has no text yet (a blank page, cover or picture).</p>';
      else renderDiffSide(adminViewOld, ops, 'del');
      renderDiffSide(adminViewNew, ops, 'add');

      const removed = ops.filter(o => o.type === 'del' && o.tok !== PARA).length;
      const added = ops.filter(o => o.type === 'add' && o.tok !== PARA).length;
      adminCompareSummary.innerHTML = '';
      if (!removed && !added) {
          adminCompareSummary.textContent = 'The words are the same. Only paragraphs or formatting differ: see Preview After Approval.';
      } else {
          // Only colour a count that is above zero, so "0 words removed" is not struck through
          const part = (n, verb, tag, cls) => {
              const el = document.createElement(n ? tag : 'span');
              if (n) el.className = cls; else el.className = 'ac-zero';
              el.textContent = `${n} word${n === 1 ? '' : 's'} ${verb}`;
              return el;
          };
          adminCompareSummary.append('Changes: ', part(removed, 'removed', 'del', 'diff-del'), ' ', part(added, 'added', 'ins', 'diff-add'));
      }
  }

  function switchAdminTab(target) {
      [tabViewCompare, tabViewPreview, tabViewImage].forEach(t => t.classList.remove('active'));
      adminViewImage.style.display = 'none';
      adminCompare.style.display = 'none';
      adminViewPreview.style.display = 'none';
      if (target === 'image') {
          tabViewImage.classList.add('active');
          adminViewImage.style.display = 'block';
      } else if (target === 'preview') {
          tabViewPreview.classList.add('active');
          adminViewPreview.style.display = 'block';
      } else {
          tabViewCompare.classList.add('active');
          adminCompare.style.display = 'flex';
      }
  }

  tabViewCompare.addEventListener('click', () => switchAdminTab('compare'));
  tabViewPreview.addEventListener('click', () => switchAdminTab('preview'));
  tabViewImage.addEventListener('click', () => switchAdminTab('image'));
  
  async function executeResolution(action) {
      if(!activeEditData) return;
      const token = sessionStorage.getItem('adminToken');
      btnApproveEdit.disabled = true;
      btnRejectEdit.disabled = true;
      
      try {
          const res = await fetch(API_BASE_URL + '/admin/edits/resolve', {
              method: 'POST',
              headers: { 
                  'Content-Type': 'application/json',
                  'Authorization': `Bearer ${token}`
              },
              body: JSON.stringify({ edit_id: activeEditData.id, action: action })
          });
          
          if(res.ok) {
              activeEditData = null;
              adminToolbar.style.opacity = '0.5';
              adminToolbar.style.pointerEvents = 'none';
              adminPlaceholderText.style.display = 'block';
              adminViewImage.style.display = 'none';
              adminCompare.style.display = 'none';
              adminViewPreview.style.display = 'none';
              
              loadPendingEdits();
              // FIX: Refresh catalog in case the approval created a new database entry!
              if (action === 'approve') loadAdminBooks();
              const result = await res.json().catch(() => ({}));
              if (result.superseded) {
                  window.showCustomAlert(`Approved. ${result.superseded} older suggestion(s) for the same page were retired, because they were written against the previous text.`);
              }
          } else {
              if (res.status === 401) return handleSessionExpired();
              const data = await res.json().catch(() => ({}));
              window.showCustomAlert(data.detail || data.error || 'Error resolving edit.');
              if (res.status === 409 || res.status === 404) loadPendingEdits(); // already decided elsewhere: refresh the queue
          }
      } catch(err) {
          window.showCustomAlert('Network error during resolution.');
      } finally {
          btnApproveEdit.disabled = false;
          btnRejectEdit.disabled = false;
      }
  }
  
  btnApproveEdit.addEventListener('click', () => executeResolution('approve'));
  btnRejectEdit.addEventListener('click', () => executeResolution('reject'));
  
  const adminBookList = document.getElementById('adminBookList');
  const btnDownloadPdf = document.getElementById('btnDownloadPdf');
  
  btnDownloadPdf.addEventListener('click', async () => {
      const selected = Array.from(adminBookList.selectedOptions).map(opt => opt.value).filter(Boolean);
      if (!selected.length) { window.showCustomAlert('Please select a book to download.'); return; }
      const token = sessionStorage.getItem('adminToken');
      btnDownloadPdf.disabled = true;
      const failed = [];
      try {
          for (let i = 0; i < selected.length; i++) {
              btnDownloadPdf.textContent = selected.length > 1 ? `Preparing ${i + 1} of ${selected.length}…` : 'Preparing PDF…';
              const res = await fetch(`${API_BASE_URL}/admin/books/download/${encodeURIComponent(selected[i])}`, {
                  headers: { 'Authorization': `Bearer ${token}`, ...NGROK_HEADERS }
              });
              if (res.status === 401) return handleSessionExpired();
              if (!res.ok) { failed.push(`${selected[i]} (${await errorText(res)})`); continue; }
              saveBlob(await res.blob(), `${selected[i]}.pdf`);
          }
          if (failed.length) window.showCustomAlert('Could not download: ' + failed.join(', '));
      } catch (e) {
          window.showCustomAlert('Error downloading PDF: ' + e.message);
      } finally {
          btnDownloadPdf.disabled = false;
          btnDownloadPdf.textContent = 'Download Selected';
      }
  });

  // Allow / stop public download for the selected books
  async function setDownloadPermission(allow) {
      const selected = Array.from(adminBookList.selectedOptions).map(opt => opt.value).filter(Boolean);
      if (!selected.length) { window.showCustomAlert('Select one or more books in the catalog first.'); return; }
      const token = sessionStorage.getItem('adminToken');
      try {
          const res = await fetch(`${API_BASE_URL}/admin/books/download-permissions`, {
              method: 'POST',
              headers: { 'Authorization': `Bearer ${token}`, 'Content-Type': 'application/json', ...NGROK_HEADERS },
              body: JSON.stringify({ books: selected, allow })
          });
          if (res.status === 401) return handleSessionExpired();
          if (!res.ok) throw new Error(await errorText(res));
          const n = selected.length;
          window.showCustomAlert(allow ? `${n} book${n === 1 ? '' : 's'} can now be downloaded by visitors.`
                                       : `${n} book${n === 1 ? '' : 's'} can no longer be downloaded by visitors.`);
          await loadAdminBooks();
          [...adminBookList.options].forEach(o => { o.selected = selected.includes(o.value); });
      } catch (e) {
          window.showCustomAlert('Could not change download permission: ' + e.message);
      }
  }
  document.getElementById('btnAllowDownload').addEventListener('click', () => setDownloadPermission(true));
  document.getElementById('btnBlockDownload').addEventListener('click', () => setDownloadPermission(false));
  const btnPromptDelete = document.getElementById('btnPromptDelete');
  const deleteConfirmModal = document.getElementById('deleteConfirmModal');
  const btnCancelDeleteModal = document.getElementById('btnCancelDeleteModal');
  const btnConfirmDelete = document.getElementById('btnConfirmDelete');
  const deleteAdminPassword = document.getElementById('deleteAdminPassword');
  const deleteConfirmError = document.getElementById('deleteConfirmError');

  window.loadAdminBooks = async function() {
      const token = sessionStorage.getItem('adminToken');
      if(!token) return;
      adminBookList.innerHTML = '<option disabled>Loading catalog...</option>';
      try {
          const res = await fetch(API_BASE_URL + '/admin/books', {
              headers: { 
                  'Authorization': `Bearer ${token}`,
                  'ngrok-skip-browser-warning': 'true'
              }
          });
          if (res.status === 401) return handleSessionExpired();
          if(res.ok) {
              const data = await res.json();
              let downloadable = new Set();
              try {
                  const pr = await fetch(API_BASE_URL + '/admin/books/download-permissions', {
                      headers: { 'Authorization': `Bearer ${token}`, ...NGROK_HEADERS }
                  });
                  if (pr.ok) downloadable = new Set((await pr.json()).allowed);
              } catch (e) { /* the list still shows, just without the marks */ }
              
              // 1. Clear BOTH dropdowns
              adminBookList.innerHTML = '';
              if (searchBookSelect) {
                  searchBookSelect.innerHTML = '<option value="all">All Books</option>';
              }

              if(data.books.length === 0) {
                  adminBookList.innerHTML = '<option disabled>No books found in database.</option>';
              } else {
                  data.books.forEach(b => {
                      // 2. Add to the Admin Panel Dropdown
                      const opt = document.createElement('option');
                      opt.value = b; 
                      opt.textContent = downloadable.has(b) ? `${b}   — Downloadable` : b;
                      if (downloadable.has(b)) opt.className = 'opt-downloadable';
                      adminBookList.appendChild(opt);

                      // 3. NEW: Add to the Public Search Dropdown at the same time!
                      if (searchBookSelect) {
                          const pubOpt = document.createElement('option');
                          pubOpt.value = b;
                          pubOpt.textContent = b.replace(/_/g, ' '); // Replaces underscores with spaces for readability
                          searchBookSelect.appendChild(pubOpt);
                      }
                  });
                  
                  // Restore user's current search selection so it doesn't reset while they are working
                  const savedBook = sessionStorage.getItem('searchBook');
                  if (savedBook && searchBookSelect) searchBookSelect.value = savedBook;
              }
          }
      } catch(e) {
          adminBookList.innerHTML = '<option disabled>Error loading books.</option>';
      }
  }

  btnPromptDelete.addEventListener('click', () => {
      const selected = Array.from(adminBookList.selectedOptions).map(opt => opt.value);
      if(selected.length === 0 || selected[0].includes('No books') || selected[0].includes('Loading')) {
          window.showCustomAlert('Please select at least one book to delete.');
          return;
      }
      deleteAdminPassword.value = '';
      deleteConfirmError.style.display = 'none';
      deleteConfirmModal.classList.add('open');
      setTimeout(() => deleteAdminPassword.focus(), 100);
  });
  
  btnCancelDeleteModal.addEventListener('click', () => { deleteConfirmModal.classList.remove('open'); });
  btnConfirmDelete.addEventListener('click', async () => {
      const pwd = deleteAdminPassword.value;
      if(!pwd) {
          deleteConfirmError.textContent = 'Admin password is required.';
          deleteConfirmError.style.display = 'block';
          return;
      }
      const selected = Array.from(adminBookList.selectedOptions).map(opt => opt.value);
      const token = sessionStorage.getItem('adminToken');
      btnConfirmDelete.disabled = true;
      btnConfirmDelete.textContent = 'Deleting...';
      try {
          const res = await fetch(API_BASE_URL + '/admin/books', {
              method: 'DELETE',
              headers: { 'Authorization': `Bearer ${token}`, 'Content-Type': 'application/json' },
              body: JSON.stringify({ books: selected, password: pwd })
          });
          const data = await res.json();
          if(res.ok) {
              deleteConfirmModal.classList.remove('open');
              loadAdminBooks(); 
              window.showCustomAlert(data.message);
          } else {
              throw new Error(data.detail || data.message || 'Deletion failed.');
          }
      } catch(e) {
          deleteConfirmError.textContent = e.message;
          deleteConfirmError.style.display = 'block';
      } finally {
          btnConfirmDelete.disabled = false;
          btnConfirmDelete.textContent = 'Permanently Delete';
      }
  });

  // ==========================================
  // WEBSOCKET: GLOBAL REAL-TIME UPDATES
  // ==========================================
  // Same server as the API: wss:// through ngrok, or ws:// / wss:// to whichever server sent this page
  const wsUrl = API_BASE_URL
      ? API_BASE_URL.replace(/^http/, 'ws') + '/ws/updates'
      : `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/updates`;
  let ws;

  function connectWebSocket() {
      ws = new WebSocket(wsUrl);
      
      ws.onmessage = (event) => {
          const data = JSON.parse(event.data);
          
          if (data.event === 'EDIT_APPROVED') {
              // Updates the public reader when an admin approves an edit
              forgetPageText(data.book_id, data.page_number);   // the cached text is now out of date
              const shown = parseReaderUrl(currentReaderUrl);   // compares the decoded title, so titles with spaces work
              const editing = rmEditContainer.getAttribute('contenteditable') === 'true';
              if (readerModal.classList.contains('open') && !editing &&
                  shown.bookId === data.book_id && String(shown.page) === String(data.page_number)) {
                  window.loadDigitalPage(data.book_id, `page_${data.page_number}.jpg`, readerViewId);
              }
          }
          else if (data.event === 'NEW_EDIT_SUGGESTED') {
              // NEW: Updates the Admin Dashboard instantly when a user submits an edit
              if (adminPanel.classList.contains('open')) {
                  loadPendingEdits();
              }
          }
      };
      
      ws.onclose = () => {
          // Reconnect automatically if the server drops
          setTimeout(connectWebSocket, 5000); 
      };
  }
  
  // Start the connection as soon as the page loads
  connectWebSocket();

  // --- STATE RESTORATION ON REFRESH ---
  const savedQuery = sessionStorage.getItem('searchQuery');
  const savedPage = sessionStorage.getItem('searchPage');
  const savedIdx = parseInt(sessionStorage.getItem('searchPageIdx')) || 0;
  
  if (savedPage && searchPageInput) searchPageInput.value = savedPage;
  
  if (savedQuery || savedPage) {
      if (savedQuery) searchInput.value = savedQuery;
      executeSearch(savedQuery || "", savedIdx);
  }

  const adminOpen = sessionStorage.getItem('adminOpen');
  if (adminOpen === 'true' && sessionStorage.getItem('adminToken')) {
         openAdminPanel();
     }

     const savedReaderUrl = sessionStorage.getItem('readerUrl');
     if (savedReaderUrl) {
         currentReaderUrl = savedReaderUrl;
         openModal(savedReaderUrl);
     }
   });