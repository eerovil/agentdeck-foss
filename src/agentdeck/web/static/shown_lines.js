// A chat can move back to an account it worked on before (#1501). The stream then sends that
// part of the chat again, whole, under a line that says so. The page already shows most of it:
// of what comes after such a line, only what is newer than the page's own last line of the same
// part is added (#6688).
(function () {
  'use strict';

  // "17" on the chat's first part, "2.17" on a later one (chat_transcript.chat_event_id).
  function place(line) {
    var id = (line.dataset.eventId || '').split('.');
    return id.length > 1 ? {part: id[0], number: Number(id[1])} : {part: '0', number: Number(id[0])};
  }

  function unseen(html, transcript) {
    if (html.indexOf('leg-switch') === -1) return html;
    var last = {};
    transcript.querySelectorAll('[data-event-id]').forEach(function (line) {
      var at = place(line);
      last[at.part] = Math.max(last[at.part] || 0, at.number);
    });
    var pushed = document.createElement('template');
    pushed.innerHTML = html;
    pushed.content.querySelectorAll('.leg-switch ~ [data-event-id]').forEach(function (line) {
      var at = place(line);
      if (at.number <= (last[at.part] || 0)) line.remove();
    });
    return pushed.innerHTML;
  }

  function define() {
    htmx.defineExtension('shown-lines', {
      transformResponse: function (text, xhr, elt) { return unseen(text, elt); }
    });
  }
  if (window.htmx) define();
  else document.addEventListener('DOMContentLoaded', define);
})();
