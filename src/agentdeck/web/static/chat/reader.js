// The lines, and where the reader is among them (#6735).
//
// A block is one line of the chat: a name, a print and one or two elements. The deck says what
// differs, in order, and `apply` makes the page agree. Elements of other scripts between the
// lines (tool heads, GitHub comments) are left alone. The place is kept by one rule: the line at
// the top of the view stays where it was, or, when following, the end stays in view.
(function () {
  'use strict';

  var ns = window.AgentDeckChat = window.AgentDeckChat || {};
  var AT_END_PX = 60;

  function elements(root) { return Array.from(root.children); }

  // Keeps the reader's place in `pane` while `stage` in it changes.
  ns.Place = function (pane, stage, topOf, signal) {
    var following = true, touching = false, mark = null;
    var lastTop = 0, stageHeight = 0, paneHeight = 0;

    function atEnd() { return pane.scrollHeight - pane.clientHeight - pane.scrollTop < AT_END_PX; }
    function toEnd() { pane.scrollTop = pane.scrollHeight; }

    function setMark() {
      var node = topOf();
      mark = node && {node: node, top: node.getBoundingClientRect().top, scrolled: pane.scrollTop};
    }

    function settle() {
      if (following) {
        if (!touching) toEnd();
      } else if (mark && mark.node.isConnected) {
        // What the reader scrolled meanwhile is theirs; the rest is what moved the line.
        var due = mark.top - (pane.scrollTop - mark.scrolled);
        var moved = mark.node.getBoundingClientRect().top - due;
        if (Math.abs(moved) >= 1) pane.scrollTop += moved;
      }
      setMark();
      stageHeight = stage.offsetHeight;
      paneHeight = pane.clientHeight;
      lastTop = pane.scrollTop;
    }

    pane.addEventListener('scroll', function () {
      if (stage.offsetHeight !== stageHeight || pane.clientHeight !== paneHeight) {
        // The page changed under the reader. Higher up than that alone can leave them, they
        // scrolled as well: to read, so the end does not take them back.
        var end = pane.scrollHeight - pane.clientHeight;
        if (pane.scrollTop < Math.min(lastTop, end) - 1) following = false;
        settle();
        return;
      }
      if (atEnd()) {
        // Only on the way down: a jump up starts here too, and its first steps are small.
        if (pane.scrollTop > lastTop) following = true;
      } else if (pane.scrollTop < lastTop - 1) following = false;
      lastTop = pane.scrollTop;
      setMark();
    }, {passive: true, signal: signal});
    pane.addEventListener('agentdeck:leave-end', function () { following = false; }, {signal: signal});
    pane.addEventListener('wheel', function (event) {
      if (event.deltaY < 0 && pane.scrollHeight > pane.clientHeight) following = false;
    }, {passive: true, signal: signal});
    pane.addEventListener('touchstart', function () { touching = true; }, {passive: true, signal: signal});
    ['touchend', 'touchcancel'].forEach(function (name) {
      pane.addEventListener(name, function (event) {
        if (event.touches.length) return;
        touching = false;
        if (following) toEnd();
      }, {passive: true, signal: signal});
    });

    var sizes = new ResizeObserver(settle);
    sizes.observe(stage);
    sizes.observe(pane);
    signal.addEventListener('abort', function () { sizes.disconnect(); });
    settle();

    return {
      settle: settle,
      follow: function () { following = true; toEnd(); settle(); }
    };
  };

  ns.Reader = function (detail, signal) {
    var transcript = detail.querySelector('.transcript');
    var head = detail.querySelector('.session-detail-head');
    var blocks = new Map();  // name -> {print, nodes}
    var order = [];
    var sends = [];  // whose lines the page came with

    function hold(name, print, nodes) {
      nodes.forEach(function (node) { node.dataset.block = name; });
      blocks.set(name, {print: print, nodes: nodes});
    }

    // As the page came: `<!--line NAME PRINT SENDS…-->` before each block.
    (function () {
      var name = null, print = null, nodes = [];
      function close() { if (name) { hold(name, print, nodes); order.push(name); } }
      Array.from(transcript.childNodes).forEach(function (node) {
        if (node.nodeType === Node.COMMENT_NODE && node.data.indexOf('line ') === 0) {
          close();
          var said = node.data.split(' ');
          name = said[1]; print = said[2]; nodes = [];
          sends = sends.concat(said.slice(3).filter(Boolean));
          node.remove();
        } else if (node.nodeType === Node.ELEMENT_NODE && name &&
            !node.matches('.tool-block-summary, .chat-note')) {  // other scripts ran first
          nodes.push(node);
        }
      });
      close();
    })();

    function firstVisible() {
      var top = head.getBoundingClientRect().bottom;
      for (var index = 0; index < order.length; index++) {
        var nodes = blocks.get(order[index]).nodes;
        for (var at = 0; at < nodes.length; at++) {
          var box = nodes[at].getBoundingClientRect();
          if (box.height && box.bottom > top) return nodes[at];
        }
      }
      return null;
    }

    var place = ns.Place(detail, detail.querySelector('.transcript-stage'), firstVisible, signal);

    function made(html, old) {
      var template = document.createElement('template');
      template.innerHTML = html;
      var nodes = elements(template.content);
      // What the reader opened stays open.
      (old || []).forEach(function (was, index) {
        var node = nodes[index];
        if (!node) return;
        if (was.classList.contains('message-expanded')) node.classList.add('message-expanded');
        if (was.tagName === 'DETAILS' && node.tagName === 'DETAILS') node.open = was.open;
      });
      return nodes;
    }

    function remove(name) {
      blocks.get(name).nodes.forEach(function (node) { node.remove(); });
      blocks.delete(name);
    }

    function nextLine(node) {
      do { node = node.nextElementSibling; } while (node && !node.dataset.block);
      return node;
    }

    function change(news) {
      (news.gone || []).forEach(function (name) { if (blocks.has(name)) remove(name); });
      var told = new Set(news.lines.map(function (line) { return line.name; }));
      order = order.filter(function (name) { return blocks.has(name) && !told.has(name); });
      var at = news.next === null ? order.length : order.indexOf(news.next);
      if (at < 0) return false;
      var after = null;  // the first element of the line below
      for (var below = at; below < order.length && !after; below++) {
        after = blocks.get(order[below]).nodes[0] || null;
      }
      for (var index = news.lines.length - 1; index >= 0; index--) {
        var line = news.lines[index], known = blocks.get(line.name);
        if (line.html === undefined && !known) return false;
        var last = known && known.nodes[known.nodes.length - 1];
        var stays = last && nextLine(last) === after;
        if (line.html !== undefined) {
          var nodes = made(line.html, known && known.nodes);
          var spot = stays ? last.nextSibling : after;  // maybe another script's element
          if (known) remove(line.name);
          hold(line.name, line.print, nodes);
          nodes.forEach(function (node) { transcript.insertBefore(node, spot); });
        } else if (last && !stays) {
          known.nodes.forEach(function (node) { transcript.insertBefore(node, after); });
        }
        after = blocks.get(line.name).nodes[0] || after;
      }
      order.splice.apply(order, [at, 0].concat(news.lines.map(function (line) { return line.name; })));
      return true;
    }

    return {
      follow: place.follow,
      sends: sends,
      first: function () { return order[0] || null; },
      shown: function () {
        return order.map(function (name) { return [name, blocks.get(name).print]; });
      },
      // False when the page and the deck disagree on what is shown: connect again.
      apply: function (news, withIt) {
        var good = change(news);
        if (withIt) withIt();
        // The text formatting and the button to the last own message listen to this.
        transcript.dispatchEvent(new CustomEvent('htmx:afterSwap', {bubbles: true, detail: {}}));
        // After the scripts that group what was added.
        queueMicrotask(place.settle);
        return good;
      }
    };
  };
})();
