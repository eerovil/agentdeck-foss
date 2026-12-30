(function () {
  'use strict';

  // A chat shows the text of an open question once (#6708). It used to stand there
  // three times: the GitHub comment with the plan, the question's own line in the
  // transcript, and the box that takes the answer.
  //
  // - The question's line is hidden while the box asks the same words, and comes back
  //   when the box goes, so the history keeps what was asked.
  // - A comment card the question links to, and mostly repeats, is folded to its one
  //   line. A tap opens it, and it is folded only once, so it stays as the reader left it.
  var activeCleanup = null;
  var REPEATS = 0.5;

  function words(text) {
    return new Set(text.toLowerCase().match(/[\p{L}\p{N}]{4,}/gu) || []);
  }

  // Is at least half of what the card shows (a closed "Details" block is not shown)
  // also in the question? About half of the linked comments are; the rest say
  // something the question does not, and stay open.
  function repeats(note, asked) {
    var body = note.querySelector('.chat-note-body');
    if (!body) return false;
    var shown = body.cloneNode(true);
    shown.querySelectorAll('details').forEach(function (block) { block.remove(); });
    var mine = words(shown.textContent);
    var theirs = words(asked);
    var both = 0;
    mine.forEach(function (word) { if (theirs.has(word)) both += 1; });
    return mine.size > 0 && both / mine.size >= REPEATS;
  }

  function apply(transcript, slot) {
    var asking = Array.prototype.map.call(
      slot.querySelectorAll('form [data-asked]'),
      function (box) { return box.dataset.asked.trim(); }
    ).filter(Boolean);
    var lines = Array.prototype.slice.call(transcript.querySelectorAll('.ev-question[data-asked]'));
    // The newest line with the words is the one the box asks; an older one was answered.
    var inBox = new Set(asking.map(function (prompt) {
      return lines.filter(function (line) { return line.dataset.asked.includes(prompt); }).pop();
    }));
    // Questions asked together share one line. Once one of them is answered the box no
    // longer holds its words, so the line shows again.
    var longestFirst = asking.slice().sort(function (a, b) { return b.length - a.length; });
    function allInBox(line) {
      var left = line.dataset.asked;
      longestFirst.forEach(function (prompt) { left = left.split(prompt).join(''); });
      return !left.trim();
    }
    lines.forEach(function (line) {
      var row = line.closest('.ev');
      if (row) row.classList.toggle('asked-in-box', inBox.has(line) && allInBox(line));
    });

    var asked = asking.concat(lines.map(function (line) { return line.dataset.asked; }));
    transcript.querySelectorAll(':scope > .chat-note:not([data-asked-folded])').forEach(function (note) {
      var link = new RegExp('#issuecomment-' + note.dataset.noteId + '(?!\\d)');
      if (!asked.some(function (text) { return link.test(text) && repeats(note, text); })) return;
      note.dataset.askedFolded = '';
      note.open = false;
    });
  }

  function init() {
    if (activeCleanup) activeCleanup();
    activeCleanup = null;
    var transcript = document.querySelector('.transcript[data-session-key]');
    var slot = document.getElementById('pending-interaction-slot');
    if (!transcript || !slot) return;
    var observer = new MutationObserver(function () { apply(transcript, slot); });
    observer.observe(transcript, { childList: true });
    observer.observe(slot, { childList: true });
    activeCleanup = function () { observer.disconnect(); };
    apply(transcript, slot);
  }

  document.addEventListener('agentdeck:session-navigation', init);
  init();
})();
