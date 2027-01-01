(function () {
  'use strict';

  // Notes a chat shows and its agent never sees (#3227): a comment the deck's own
  // GitHub account posted on the chat's issue or pull request. The server keeps the
  // chat's notes in the hidden #chat-notes block (rendered with the page, then
  // replaced over the stream when one lands or changes), and this puts a copy of
  // each into the transcript at its time.
  //
  // It runs on the DOM for the same reason tool_call_groups.js does: transcript rows
  // arrive one stream fragment at a time and "load earlier" prepends history, so a
  // note's place is re-derived from what is actually on screen. A note older than
  // the first row on screen goes first once the chat's beginning is loaded, and
  // waits for "load earlier" while it is not.
  var activeCleanup = null;

  function timeOf(node) {
    var time = node.querySelector && node.querySelector('time.ev-time[datetime]');
    var when = time ? Date.parse(time.getAttribute('datetime')) : NaN;
    return isNaN(when) ? null : when;
  }

  function escapeText(s) {
    return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  // GitHub's rendering of a ```mermaid block is only a placeholder its own page fills
  // in, so a diagram comment showed as raw code here (#3927). Each one is drawn in the
  // deck's diagram frame instead, in the deck's colours, with the comment's
  // `- **amber**: …` legend keeping those colours off the groups as a diagram file's does.
  function drawDiagrams(copy) {
    var live = window.AgentdeckLiveHtml;
    if (!live) return;
    var legend = [];
    copy.querySelectorAll('li > strong:first-child').forEach(function (b) {
      var name = b.textContent.trim().toLowerCase();
      if (/^(blue|violet|teal|amber|rose|green)$/.test(name)) legend.push(name);
    });
    copy.querySelectorAll('section[data-type="mermaid"]').forEach(function (section) {
      var plain = section.querySelector('[data-plain]');
      var code = section.querySelector('pre');
      var src = plain ? plain.getAttribute('data-plain') : (code ? code.textContent : '');
      if (!src || !src.trim()) return;
      var holder = document.createElement('div');
      holder.innerHTML = live.mermaid(escapeText(src.replace(/\n+$/, '')), {}, false, legend);
      section.replaceWith(holder.firstChild);
    });
  }

  function place(source, transcript) {
    var notes = Array.prototype.slice.call(source.querySelectorAll(':scope > .chat-note'));
    var wanted = {};
    var replaced = {};
    notes.forEach(function (note) { wanted[note.dataset.noteId] = note; });
    // A copy whose note was deleted or edited since goes; an edit is placed again,
    // open or folded as the reader had it.
    Array.prototype.slice.call(transcript.querySelectorAll(':scope > .chat-note'))
      .forEach(function (copy) {
        var note = wanted[copy.dataset.noteId];
        if (!note || note.dataset.noteVersion !== copy.dataset.noteVersion) {
          replaced[copy.dataset.noteId] = copy;
          copy.remove();
        }
      });
    notes.forEach(function (note) {
      var id = note.dataset.noteId;
      if (transcript.querySelector(':scope > .chat-note[data-note-id="' + id + '"]')) return;
      var when = Date.parse(note.dataset.noteAt);
      if (isNaN(when)) return;
      var rows = Array.prototype.slice.call(transcript.children).filter(function (row) {
        return timeOf(row) !== null;
      });
      // Older than every row on screen: its place is in history still to load, unless
      // the chat's beginning is already here (no "load earlier" button left).
      if ((!rows.length || when < timeOf(rows[0])) &&
          document.querySelector('[data-chat-earlier]:not([hidden])')) return;
      var after = null;
      for (var i = 0; i < rows.length; i++) {
        if (timeOf(rows[i]) > when) break;
        after = rows[i];
      }
      var copy = note.cloneNode(true);
      copy.classList.add('ev');
      copy.id = 'chat-note-' + id;
      var old = replaced[id];
      if (old) {
        copy.open = old.open;
        // asked_once.js folds a card only once, so the new copy keeps its mark.
        if ('askedFolded' in old.dataset) copy.dataset.askedFolded = '';
      }
      drawDiagrams(copy);
      transcript.insertBefore(copy, after ? after.nextSibling : (rows[0] || null));
    });
  }

  function init() {
    if (activeCleanup) activeCleanup();
    activeCleanup = null;
    var source = document.getElementById('chat-notes');
    var transcript = document.querySelector('.transcript[data-session-key]');
    if (!source || !transcript) return;
    // childList only: a placed copy changes the transcript's children once, and the
    // pass it wakes finds every note already in place.
    var observer = new MutationObserver(function () { place(source, transcript); });
    observer.observe(transcript, { childList: true });
    observer.observe(source, { childList: true });
    activeCleanup = function () { observer.disconnect(); };
    place(source, transcript);
  }

  window.AgentDeckChatNotes = { init: init, place: place };
  document.addEventListener('agentdeck:session-navigation', init);
  init();
})();
