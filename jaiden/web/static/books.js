/* Sportsbook names and badges, shared by the app and the public track record. The list comes from /api/options. */
window.BOOKS = {};
window.booksReady = fetch("/api/options").then((r) => r.json()).then((o) => {
  for (const b of o.books) window.BOOKS[b.key] = b;
  return o;
}).catch(() => ({ books: [], teams: {}, sports: [], focus: [] }));
window.bookName = (k) => (window.BOOKS[k] ? window.BOOKS[k].name : k || "");
/* A small brand-coloured badge. If a real logo exists at /static/books/<key>.svg it covers the initials. */
window.bookBadge = (k) => {
  const b = window.BOOKS[k];
  if (!b) return "";
  return `<span class="bk" style="--bk:${b.color};--bk-ink:${b.ink}" aria-hidden="true">${b.initials}<img src="/static/books/${b.key}.svg" alt="" onerror="this.remove()"></span>`;
};
window.bookLabel = (k) => `<span class="bk-label">${window.bookBadge(k)}${(window.bookName(k) || "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]))}</span>`;
