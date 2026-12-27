// Quote part of an earlier message (#6180): select text in the transcript, tap
// "Quote", and it lands in the message box as `> ` lines under any draft.
//
// Everything is delegated off `document`, so a chat opened in-page through
// session_navigation.js needs no re-init hook.
(function () {
  'use strict';

  var TEXTS = '.transcript .ev-text, .transcript .q-text';
  var EDGE_PX = 8;
  // A phone draws its selection handles under the last line.
  var GAP_PX = window.matchMedia('(pointer: coarse)').matches ? 30 : 8;
  var button = null;
  var pressed = null;
  var frame = 0;

  function composer() {
    var box = document.getElementById('inject-message');
    if (!box || !box.offsetParent || box.disabled) return null;
    return document.body.classList.contains('kiosk-page') ? null : box;
  }

  function selected() {
    var selection = window.getSelection();
    if (!selection || !selection.rangeCount || selection.isCollapsed) return null;
    return selection.getRangeAt(0);
  }

  // The selected part of each message on its own: a selection may start in one message
  // and end in the next, and the names and times between them are not part of the quote.
  function parts(range) {
    var root = range.commonAncestorContainer;
    if (root.nodeType !== 1) root = root.parentElement;
    var own = root && root.closest(TEXTS);
    var texts = own ? [own] : Array.from(root ? root.querySelectorAll(TEXTS) : []);
    // A folded row (a closed tool call, a hidden one) is not on screen, so not quoted.
    return texts.filter(function (text) {
      return !text.closest('details:not([open])') && text.getClientRects().length &&
        range.intersectsNode(text);
    })
      .map(function (text) {
        var part = document.createRange();
        part.selectNodeContents(text);
        if (range.compareBoundaryPoints(Range.START_TO_START, part) > 0) {
          part.setStart(range.startContainer, range.startOffset);
        }
        if (range.compareBoundaryPoints(Range.END_TO_END, part) < 0) {
          part.setEnd(range.endContainer, range.endOffset);
        }
        return part;
      }).filter(function (part) { return part.toString().trim(); });
  }

  // innerText of a laid-out copy keeps the line breaks between paragraphs and list
  // items, which Range.toString() drops.
  function textOf(part) {
    var copy = document.createElement('div');
    copy.className = 'ev-text message-quote-copy';
    copy.setAttribute('data-md', '');
    copy.appendChild(part.cloneContents());
    copy.querySelectorAll('iframe, button').forEach(function (node) { node.remove(); });
    document.body.appendChild(copy);
    var text = copy.innerText;
    copy.remove();
    return text.replace(/\n{3,}/g, '\n\n').replace(/^\s*\n|\s+$/g, '');
  }

  function quoteOf(range) {
    return parts(range).map(textOf).filter(Boolean).join('\n\n').split('\n')
      .map(function (line) { return ('> ' + line).trimEnd(); }).join('\n');
  }

  function insert(quote) {
    var box = composer();
    if (!box || !quote) return;
    var draft = box.value.trimEnd();
    box.value = (draft ? draft + '\n\n' : '') + quote + '\n\n';
    // Draft persistence and the autocomplete both listen for `input`.
    box.dispatchEvent(new Event('input', { bubbles: true }));
    box.focus({ preventScroll: true });
    box.setSelectionRange(box.value.length, box.value.length);
    box.scrollTop = box.scrollHeight;
  }

  function hide() {
    if (button) button.hidden = true;
  }

  function build() {
    button = document.createElement('button');
    button.type = 'button';
    button.className = 'message-quote';
    button.textContent = '❝ Quote';
    button.hidden = true;
    // Pressing the button may clear the selection before the click arrives, so the
    // quote is taken here.
    button.addEventListener('pointerdown', function () {
      var range = selected();
      pressed = range ? quoteOf(range) : null;
    });
    button.addEventListener('pointercancel', function () { pressed = null; place(); });
    button.addEventListener('mousedown', function (event) { event.preventDefault(); });
    button.addEventListener('click', function () {
      var range = selected();
      var quote = pressed || (range ? quoteOf(range) : '');
      pressed = null;
      window.getSelection().removeAllRanges();
      hide();
      insert(quote);
    });
    document.body.appendChild(button);
  }

  function place() {
    frame = 0;
    if (pressed) return;
    var range = selected();
    var box = range && composer();
    var found = box ? parts(range) : [];
    if (!found.length) { hide(); return; }
    var first = found[0].getBoundingClientRect();
    var rects = found[found.length - 1].getClientRects();
    var last = rects[rects.length - 1];
    var floor = (box.closest('form') || box).getBoundingClientRect().top;
    // Scrolled out of sight: nothing to point at.
    if (!last || last.bottom < 0 || first.top > floor) { hide(); return; }
    if (!button) build();
    button.hidden = false;
    var left = Math.min(last.right - button.offsetWidth / 2,
      window.innerWidth - button.offsetWidth - EDGE_PX);
    var top = Math.min(last.bottom + GAP_PX, floor - button.offsetHeight - EDGE_PX);
    button.style.left = Math.max(EDGE_PX, left) + 'px';
    button.style.top = Math.max(EDGE_PX, top) + 'px';
  }

  function schedule() {
    if (!frame) frame = requestAnimationFrame(place);
  }

  // A press dragged off the button never clicks; the next press anywhere forgets it.
  document.addEventListener('pointerdown', function () {
    if (pressed) { pressed = null; schedule(); }
  }, true);
  document.addEventListener('selectionchange', schedule);
  document.addEventListener('scroll', function () {
    if (button && (!button.hidden || selected())) schedule();
  }, { passive: true, capture: true });
  window.addEventListener('resize', schedule);
  document.addEventListener('agentdeck:session-navigation', schedule);
})();
