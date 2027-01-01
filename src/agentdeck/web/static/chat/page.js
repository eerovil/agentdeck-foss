// Puts the chat page together, and talks with the deck (#6735): one stream tells everything in
// order, and one address takes what this page shows and asks for.
(function () {
  'use strict';

  var ns = window.AgentDeckChat = window.AgentDeckChat || {};
  var AGAIN_MS = 2000;
  var leave = null;

  // In an extra pane every address of a chat keeps the pane: without it the frame would get
  // the whole page, with its top bar and list.
  function here(href) {
    var url = new URL(href, location.href);
    if (document.body.classList.contains('session-pane-page') &&
        url.origin === location.origin && /^\/(sessions|chats)\//.test(url.pathname)) url.searchParams.set('pane', 'extra');
    return url.href;
  }
  document.addEventListener('click', function (event) {
    var link = event.target.closest('.session-pane-page .chat-page a[href]');
    if (!link || link.target || event.defaultPrevented || event.button ||
        event.ctrlKey || event.metaKey || event.shiftKey) return;
    var href = here(link.href);
    if (href === link.href) return;
    event.preventDefault();
    location.assign(href);
  });

  function mount() {
    var detail = document.querySelector('.session-detail.chat-page');
    if (detail && detail.dataset.chatReady) return;
    if (leave) leave.abort();
    leave = null;
    if (!detail) return;
    detail.dataset.chatReady = 'true';
    leave = new AbortController();
    start(detail, leave.signal);
  }

  function writing(detail, address, signal, ask, reader) {
    var box = null;

    var form = detail.querySelector('[data-chat-box]');
    var shelf = ns.Shelf(form && form.dataset.shelf || detail.dataset.chat, function () {
      if (box) box.sayAlways('This browser keeps nothing for this page: unsent words are gone when it closes.');
    });
    var outbox = ns.Outbox(detail.querySelector('[data-chat-bubbles]'), address + '/messages', {
      shelf: shelf,
      chat: detail.dataset.chat,
      box: {
        updateCost: function (previous, fresh) { if (box) box.updateCost(previous, fresh); },
        restore: function (id, auto) { return box && box.restore(id, auto); },
        say: function (words) { if (box) box.say(words); },
        isEmpty: function () { return !!box && box.isEmpty(); }
      },
      alive: function () { return !signal.aborted; },
      ask: function () { if (!signal.aborted) ask(); },
      // The first side message was sent from here: its chat takes this page's place, once.
      // With something new in the box the link in the bubble is the way there.
      started: reader && function (path) {
        if (!signal.aborted && box && box.isEmpty()) location.replace(here(path));
      }
    });
    if (reader) outbox.settle(reader.sends);
    if (form) {
      box = ns.Box(form, shelf, signal, function (text, revision, files, options, at) {
        var sent = outbox.press(text, revision, files, options, at);
        if (reader) reader.follow();
        return sent;
      });
    }

    outbox.say = function (message) { if (box) box.say(message); };
    return outbox;
  }

  // Other pages already have their own updates. Ask on those events and on a
  // press deadline, never start another stream or interval.
  var mounts = new Map();
  function compact(detail) {
    var controller = new AbortController();
    var signal = controller.signal;
    mounts.set(detail, controller);
    var form = detail.querySelector('[data-chat-box]');
    var address = '/sessions/' + encodeURIComponent(form.dataset.session);
    var outbox = writing(detail, address, signal, ask);
    var busy = false, again = false, tools = !form.querySelector('.composer-box').hidden;
    async function ask() {
      if (busy) { again = true; return; }
      busy = true;
      try {
        var answer = await fetch(address + '/messages/status', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({presses: outbox.asking(), tools: tools}), signal: AbortSignal.timeout(10000)
        });
        if (!answer.ok) throw Error();
        var news = await answer.json();
        if (signal.aborted) return;
        if (tools) {
          tools = false;
          form.dispatchEvent(new CustomEvent('chat:tools', {detail: news}));
        }
        outbox.rows(news.sends);
        outbox.told(news.fates);
      } catch (_) {
        if (!signal.aborted && Object.keys(outbox.asking()).length) setTimeout(ask, AGAIN_MS);
      } finally {
        busy = false;
        if (again && !signal.aborted) { again = false; ask(); }
      }
    }
    function changed() {
      if (detail.querySelector('[data-send-id]')) ask();
    }
    document.addEventListener('htmx:sseMessage', changed, {signal: signal});
    window.addEventListener('online', ask, {signal: signal});
    ask();
  }

  function otherPages() {
    mounts.forEach(function (controller, detail) {
      if (detail.isConnected) return;
      controller.abort();
      mounts.delete(detail);
    });
    document.querySelectorAll('[data-chat-compact]').forEach(function (detail) {
      if (!mounts.has(detail)) compact(detail);
    });
  }
  new MutationObserver(function (records) {
    if (records.some(function (r) {
      return [...r.addedNodes, ...r.removedNodes].some(function (node) {
        return node.nodeType === 1 && (node.matches('[data-chat-compact]') || node.querySelector('[data-chat-compact]'));
      });
    })) otherPages();
  }).observe(document.body, {childList: true, subtree: true});
  otherPages();

  document.addEventListener('change', function (event) {
    var tick = event.target.closest('[data-chat-preset]');
    if (!tick) return;
    var form = Array.from(document.querySelectorAll('[data-chat-compact] form[data-work]')).find(function (f) {
      return f.dataset.work === tick.dataset.chatPreset && !JSON.parse(f.dataset.options).question;
    });
    if (form) form.dispatchEvent(new CustomEvent('chat:preset', {detail: tick.checked ? tick.dataset.on : tick.dataset.off}));
    tick.checked = !tick.checked; // The issue itself confirms the change.
  });

  function start(detail, signal) {
    var slot = detail.querySelector('[data-chat-story]');
    var form = detail.querySelector('[data-chat-box]');
    var earlier = detail.querySelector('[data-chat-earlier]');
    var trouble = detail.querySelector('[data-chat-trouble]');
    var halt = detail.querySelector('[data-chat-stop]');
    var address = '/sessions/' + encodeURIComponent(detail.dataset.sessionKey);
    var stream = null;    // the connection's id, once it has said it
    var receipt = null;
    var introduced = '';  // the connection that knows what this page shows
    var wanted = null;    // the block that lines are wanted from above
    var asking = false, askAgain = false;
    var reader = ns.Reader(detail, signal);
    var outbox = writing(detail, address, signal, ask, reader);

    var main = form && form.querySelector('[data-main-chat]');
    var stage = detail.querySelector('.transcript-stage');
    var legs = new Set(JSON.parse(stage.dataset.forkLegs));
    var busy = JSON.parse(stage.dataset.working);
    var limits = JSON.parse(stage.dataset.forkAfter);
    function replyActions() {
      // A later prompt proves the previous turn finished even if the runner is offline.
      var ended = busy === false;
      Array.from(stage.querySelectorAll('.ev[data-event-seq]')).reverse().forEach(function (line) {
        if (line.classList.contains('user') && !line.querySelector('.ev-answer')) ended = true;
        if (!line.classList.contains('assistant')) return;
        var cut = line.querySelector('[data-chat-cut]');
        var source = line.dataset.eventSessionKey;
        if (cut) cut.hidden = !form || !ended || !legs.has(source) || !trouble.hidden ||
          !(Number(line.dataset.eventSeq) > limits[source]);
        ended = false;
      });
      if (main) detail.querySelectorAll('[data-chat-return]').forEach(function (b) { b.hidden = false; });
    }
    replyActions();
    detail.addEventListener('click', async function (event) {
      var button = event.target.closest('[data-chat-cut],[data-chat-return]');
      if (!button || !form) return;
      var line = button.closest('[data-event-seq]');
      if (button.hasAttribute('data-chat-cut')) {
        location.assign(here(address + '?' + new URLSearchParams({writing: 'cut',
          line: line.dataset.eventSeq, source: line.dataset.eventSessionKey})));
      } else if (main) {
        var words = line.querySelector('.ev-text').innerText;
        var target = ns.Shelf(main.dataset.mainChat, function () {});
        if (!await target.append(words)) outbox.say('Could not save this reply. Copy it to the main chat.');
        else if (!signal.aborted) location.assign(here(main.href));
      }
    }, {signal: signal});
    if (halt) halt.addEventListener('click', async function () {
      var turn = halt.dataset.chatStop;
      if (!turn || halt.disabled) return;
      halt.disabled = true;
      var said = 'Not known if the work stopped. Check before pressing again.';
      try {
        var answer = await fetch(address + '/stop', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          signal: AbortSignal.timeout(20000), body: JSON.stringify({turn: turn})
        });
        if (answer.ok) said = '';
        else if ([403, 409].includes(answer.status)) said = (await answer.json()).detail;
      } catch (_) { /* not known */ }
      if (signal.aborted) return;
      if (said) outbox.say(said);
      // Stopped, it waits for the stream to say so; a new turn gets a button of its own.
      if (halt.dataset.chatStop === turn) halt.disabled = !said;
    }, {signal: signal});
    detail.addEventListener('submit', function (event) {
      if (!event.target.matches('form[data-chat-next]')) return;
      event.preventDefault();
      var asked = Object.fromEntries(new FormData(event.target));
      if (event.submitter && event.submitter.value === 'handoff') asked.handoff = true;
      event.target.closest('[popover]').hidePopover();
      form.dispatchEvent(new CustomEvent('chat:next', {detail: asked}));
    }, {signal: signal});
    async function ask() {
      if (asking) { askAgain = true; return; }
      asking = true;
      do {
        askAgain = false;
        var to = stream, said = {stream: to, earlier: wanted, presses: outbox.asking()};
        if (!to || signal.aborted) break;
        if (!document.hidden && receipt) {
          said.receipt = receipt;
          said.work = detail.dataset.chatWorkId;
        }
        if (introduced !== to) said.shown = reader.shown();
        try {
          var answer = await fetch(address + '/story', {
            method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(said)
          });
          if (answer.ok) introduced = to;
          else if (answer.status === 410 && stream === to) stream = null;  // the next one says hello
          else throw new Error(answer.status);
        } catch (_) {
          await new Promise(function (done) { setTimeout(done, AGAIN_MS); });
          askAgain = true;
        }
      } while (askAgain);
      asking = false;
    }

    function connectAgain() {
      stream = null;
      htmx.reconnectSSE(document.body, true);
    }

    document.addEventListener('visibilitychange', function () {
      if (!document.hidden && receipt) ask();
    }, {signal:signal});
    function heard(news) {
      if (news.hello) receipt = null;
      if (news.receipt && stream) {
        receipt = news.receipt;
        if (!document.hidden) ask();
      }
      if (news.hello) { stream = news.hello; ask(); }
      if (news.lines) {
        var proven = news.lines.flatMap(function (line) { return line.sends || []; });
        // The line comes and its bubble goes in one step.
        if (!reader.apply(news, function () { outbox.settle(proven); })) connectAgain();
      }
      if (news.working !== undefined) busy = news.working;
      if (news.fork_after) Object.assign(limits, news.fork_after);
      if (news.sends && (!form || !JSON.parse(form.dataset.options).action)) outbox.rows(news.sends);
      if (news.fates) outbox.told(news.fates);
      if (news.more !== undefined) earlier.hidden = !news.more;
      if (news.earlier && news.earlier === wanted) { wanted = null; earlier.disabled = false; }
      if (news.trouble !== undefined) {
        trouble.textContent = news.trouble;
        trouble.hidden = !news.trouble;
      }
      if (news.lines || news.fork_after || news.working !== undefined || news.trouble !== undefined) replyActions();
      if (halt && news.turn !== undefined && news.turn !== halt.dataset.chatStop) {
        halt.dataset.chatStop = news.turn;
        halt.hidden = !news.turn;
        halt.disabled = false;
      }
      ns.questions(detail, news);
      if (news.more !== undefined || news.earlier || news.lines) jump();
    }

    slot.addEventListener('htmx:sseBeforeMessage', function (event) {
      event.preventDefault();  // nothing is swapped in
      heard(JSON.parse(event.detail.data));
      // base.html takes a stream that says nothing for a dead one.
      document.body.dispatchEvent(new CustomEvent('htmx:sseMessage', {detail: {}}));
    }, {signal: signal});

    earlier.addEventListener('click', function () {
      wanted = reader.first();
      if (!wanted) return;
      earlier.disabled = true;
      ask();
    }, {signal: signal});

    var target = location.hash.slice(1);
    function jump() {
      if (!target || !target.startsWith('event-')) return;
      var line = document.getElementById(target);
      if (line && detail.contains(line)) {
        target = '';
        line.scrollIntoView({block:'center'});
      } else if (stream && !earlier.hidden && !earlier.disabled) earlier.click();
    }
    window.addEventListener('hashchange', function () {
      target = location.hash.slice(1);
      jump();
    }, {signal:signal});
    requestAnimationFrame(jump);
    ns.watchBack(signal);
  }

  document.addEventListener('agentdeck:session-navigation', mount);
  mount();
})();
