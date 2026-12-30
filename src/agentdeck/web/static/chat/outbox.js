// The messages below the lines: what was pressed here, and what the deck's core has under way
// (#6735). The core's row is the truth once it is there. Until then:
//
// - 200 says the deck has it, and 422 to the only request there was says it surely has not.
// - Anything else is "not known". The page then asks about the id. Only the page that was
//   pressed, still open and within 30 seconds, sends the same id again when it was never seen.
// - The words are never offered for sending again on "never seen" alone: the first request may
//   still arrive.
(function () {
  'use strict';

  var ns = window.AgentDeckChat = window.AgentDeckChat || {};
  var REPEAT_FOR_S = 30;
  var ANSWER_WITHIN_MS = 10000;
  var AGAIN_MS = 1500;
  var NOT_KNOWN = 'Not known if it arrived. If it does, it shows in the chat.';
  var CLOSED = 'Did not leave';
  var GONE = ['read', 'cancelled', 'dismissed'];

  // `on`: shelf, box, alive() and ask(), which asks the deck about `asking()`.
  ns.Outbox = function (place, address, on) {
    var presses = new Map();
    var rows = [];
    var listed = new Set();   // ever among the core's rows
    var settled = new Set();  // drawn as a line, or put away: never a bubble again
    var bubbles = new Map();

    function now() { return Date.now() / 1000; }

    Object.entries(on.shelf.read().presses).forEach(function (item) {
      var kept = item[1];
      presses.set(item[0], {
        id: item[0], options: kept.options || {}, text: kept.text, files: kept.files || [], secret: kept.secret, at: kept.at, here: false, closing: kept.closing, requests: 0, refused: kept.refused,
        words: kept.refused || 'Checking if it arrived…', bad: !!kept.refused
      });
    });

    function forget(id) {
      presses.delete(id);
      on.shelf.drop(id);
    }

    function button(words, act) {
      var made = document.createElement('button');
      made.type = 'button';
      made.textContent = words;
      made.addEventListener('mousedown', function (event) { event.preventDefault(); });
      made.addEventListener('click', act);
      return made;
    }

    function draw(item) {
      var bubble = bubbles.get(item.id);
      if (!bubble) {
        bubble = document.createElement('div');
        bubble.dataset.sendId = item.id;
        bubble.innerHTML = '<div class="ev-text"></div><div class="chat-bubble-foot"></div>';

        bubbles.set(item.id, bubble);
      }
      var look = JSON.stringify(item);
      if (bubble.dataset.look !== look) {
        bubble.dataset.look = look;
        bubble.firstChild.textContent = [item.secret ? 'Temporary secret' : item.text].concat((item.files || []).map(function (f) {
          return f.name;
        })).join('\n');
        bubble.className = 'ev user chat-bubble' + (item.bad ? ' bad' : '');
        var foot = bubble.lastChild;
        foot.replaceChildren(document.createTextNode(item.words));
        if (item.path) {
          var link = document.createElement('a');
          link.href = item.path;
          link.textContent = ' Open chat';
          foot.append(link);
        }
        if (item.back) {
          foot.append(button(item.words === CLOSED ? 'Back to the box' : 'Move to the box', async function () {
            if (!await on.box.restore(item.id, false)) return;
            forget(item.id);
            render();
          }));
        }
        [['cancel', 'Cancel'], ['again', 'Send again'], ['dismiss', 'Dismiss']].forEach(function (pair) {
          if (!item[pair[0]]) return;
          foot.append(button(pair[1], async function (event) {
            var control = event.currentTarget;
            control.disabled = true;
            var reply = await action(item, pair[0]);
            if (!on.alive()) return;
            if (!reply || !reply.state) {
              on.box.say(reply && reply.refused || 'No answer. Check the message before trying again.');
            }
            control.disabled = false;
            on.ask();
          }));
        });
      }
      return bubble;
    }

    function render() {
      var items = rows.filter(function (row) { return !settled.has(row.id); }).map(function (row) {
        return {...row,
                bad: row.state === 'not sent' || row.state === 'not known'};
      });
      presses.forEach(function (press) {
        if (settled.has(press.id) || listed.has(press.id)) return;
        items.push({id: press.id, text: press.text, secret: press.secret, files: press.files, words: press.words, path: press.path, bad: press.bad,
                    back: !!press.refused && !press.secret});
      });
      var stay = new Set();
      items.forEach(function (item, index) {
        var bubble = draw(item);
        stay.add(item.id);
        if (place.children[index] !== bubble) place.insertBefore(bubble, place.children[index] || null);
      });
      bubbles.forEach(function (bubble, id) {
        if (stay.has(id)) return;
        bubble.remove();
        bubbles.delete(id);
      });
    }

    async function action(item, name) {
      try {
        var answer = await fetch(address + '/' + name, {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          signal: AbortSignal.timeout(ANSWER_WITHIN_MS),
          body: JSON.stringify({id: item.id, seen: item.seen})
        });
        if (answer.ok || answer.status === 422) return await answer.json();
      } catch (_) { /* no proof */ }
    }

    function closed(press) {
      press.refused = press.words = CLOSED;
      press.path = null;
      press.bad = true;
      on.shelf.refused(press.id, CLOSED);
    }

    async function close(press) {
      press.running = true;
      press.closing = true;
      await on.shelf.closing(press.id);
      var result = await action(press, 'close');
      press.running = false;
      if (!presses.has(press.id) || press.saved) return;
      if (result && result.state === 'cancelled') closed(press);
      else if (result && result.state) saved(press, result.state);
      else if (on.alive()) setTimeout(on.ask, AGAIN_MS);
      render();
    }

    function saved(press, state, fate) {
      if (press.options.action || fate && (fate.starting || fate.session)) {
        if (state === 'not sent' || state === 'cancelled') { closed(press); return; }
        press.saved = true;
        press.bad = state === 'not known';
        press.words = press.bad ? NOT_KNOWN : 'Starting…';
        press.path = '/sessions/starting/' + press.id;
        if (fate && fate.session) {
          press.path = '/sessions/' + encodeURIComponent(fate.session);
          if (!press.bad) press.words = 'Started.';
          on.shelf.drop(press.id);
          if (!press.linked && !press.bad && press.here && press.options.action === 'side' && on.started) {
            on.started(press.path);
          }
          press.linked = true;
        }
        return;
      }
      on.shelf.drop(press.id);
      press.saved = true;
      press.lost = press.bad = false;
      press.words = 'On its way';
      if (GONE.includes(state)) settled.add(press.id);
      if (settled.has(press.id) || listed.has(press.id)) presses.delete(press.id);
    }

    function unknown(press) {
      press.lost = press.bad = press.secret || !press.here || now() - press.at >= REPEAT_FOR_S;
      press.words = press.lost ? NOT_KNOWN : 'No answer yet. Checking…';
    }

    async function request(press, sensitive) {
      if (press.running) return;
      press.running = true;
      press.requests += 1;
      var answer = null, told = null;
      var stop = new AbortController();
      var timer = setTimeout(function () { stop.abort(); }, ANSWER_WITHIN_MS);
      try {
        answer = await fetch(sensitive ? address.replace(/messages$/, 'secret') : address, {
          method: 'POST', headers: {'Content-Type': 'application/json'}, signal: stop.signal,
          body: JSON.stringify({...press.options, id: press.id, text: sensitive || press.text, chat: on.chat, files: press.files.map(function (f) { return f.id; })})
        });
        told = await answer.json();
      } catch (_) { /* not known */ }
      clearTimeout(timer);
      press.running = false;
      var wake = press.options.wake;
      if (on.alive()) {
        if (told && answer.status === 422 && told.refused && 'cold' in told) on.box.updateCost(wake, told.cold);
        else if (wake) on.box.updateCost(wake, told && answer.status === 200 && told.state ? null : undefined);
      }
      if (!presses.has(press.id)) return;  // the stream settled it meanwhile
      if (told && answer.status === 200 && told.state) {
        if (told.start && !press.options.action) press.options.action = 'next';
        saved(press, told.state);
        on.ask();
        // Its row comes on the stream. If it was read before that, only its fate tells.
        setTimeout(function () { if (presses.has(press.id)) on.ask(); }, 3000);
      } else if (told && told.conflict) {
        forget(press.id);
        on.box.say(told.conflict);
      } else if (told && answer.status === 422 && told.refused && press.requests === 1) {
        if (press.secret && !press.text) {
          forget(press.id);
          if (on.alive()) on.box.say(told.refused);
        } else await refuse(press, told.refused);
      } else {
        unknown(press);
        setTimeout(on.ask, press.requests > 1 ? AGAIN_MS : 0);
      }
      render();
    }

    async function refuse(press, reason) {
      on.shelf.refused(press.id, reason);
      if (on.alive() && on.box.isEmpty() && await on.box.restore(press.id, true)) {
        on.box.say(reason);
        forget(press.id);
        return;
      }
      press.refused = press.words = reason;
      press.bad = true;
    }

    render();
    return {
      // The words are on the page at once; they leave when no other tab has sent them.
      press: async function (text, revision, files, options, at) {
        var secret = ns.hasSecret(text);
        var sensitive = secret ? text : null;
        if (secret) text = text.slice(0, text.indexOf('/secret')).trimEnd();
        var press = {id: revision, options: options, text: text, secret: secret, files: files, at: at ? at / 1000 : now(), here: true, requests: 0, words: 'Sending…'};
        presses.set(press.id, press);
        render();
        var first = await on.shelf.claim(revision, press.id, {options: options, text: text, at: press.at, files: files, secret: secret});
        if (!first) {
          presses.delete(press.id);
          render();
          return false;
        }
        request(press, sensitive);
        return true;
      },
      // The ids to ask the deck about, with the times of their presses.
      asking: function () {
        var asked = {};
        presses.forEach(function (press) {
          if (!press.linked && !press.refused && !press.running && !listed.has(press.id)) asked[press.id] = press.at || null;
        });
        return asked;
      },
      told: function (fates) {
        Object.entries(fates).forEach(function (item) {
          var press = presses.get(item[0]), state = item[1].state;
          if (!press || press.running || press.refused) return;
          if (state === 'cancelled' && (press.closing || item[1].reason === 'Given up')) {
            closed(press);
            return;
          }
          if (item[1].session || item[1].starting || (state !== 'never seen' && state !== 'not known')) {
            saved(press, state, item[1]);
          } else if (press.saved) {
            return;
          } else if (state === 'never seen' && !press.secret && press.here && on.alive() &&
                     now() - press.at < REPEAT_FOR_S) {
            press.words = 'Sending…';
            press.bad = false;
            request(press);
          } else {
            unknown(press);
            if (state === 'never seen' && press.at && on.alive()) {
              var left = REPEAT_FOR_S - (now() - press.at);
              if (left <= 0) close(press);
              else setTimeout(on.ask, Math.ceil(left * 1000));
            }
          }
        });
        render();
      },
      rows: function (now) {
        rows = now;
        now.forEach(function (row) {
          listed.add(row.id);
          if (presses.has(row.id)) forget(row.id);
        });
        render();
      },
      // These have a line now. Called in the same step as the line is drawn.
      settle: function (ids) {
        ids.forEach(function (id) {
          settled.add(id);
          if (presses.has(id)) forget(id);
        });
        if (ids.length) render();
      }
    };
  };
})();

// An answer never becomes a message. After losing a reply only ask about its id.
// At the deadline the server closes a never-seen id against a late first request.
(function () {
  'use strict';
  var ns = window.AgentDeckChat;
  var checking = new Map();
  // One press may answer several questions: each hears of it, and its newest listener only.
  ns.answerFate = function (row, done) {
    var entry = checking.get(row.press);
    if (entry) { entry.waiting.set(row.key, done); return; }
    entry = {check: check, waiting: new Map([[row.key, done]]), delay: 1000,
      done: function (result) { entry.waiting.forEach(function (tell) { tell(result); }); }};
    async function check() {
      if (checking.get(row.press) !== entry || entry.busy) return;
      clearTimeout(entry.deadline);
      entry.busy = true;
      var result;
      try {
        var reply = await fetch('/chat/answer-status', {method: 'POST',
          body: new URLSearchParams({press: row.press, at: row.at}), signal: AbortSignal.timeout(10000)});
        if (reply.ok) result = await reply.json();
      } catch (_) {}
      entry.busy = false;
      if (result && ['taken', 'read', 'not sent', 'cancelled'].includes(result.state)) {
        checking.delete(row.press);
        entry.done(result);
        return;
      }
      entry.done(result || {state: 'not known'});
      var left = Math.ceil((row.at + 30) * 1000 - Date.now());
      if (left > 0 || !result || result.state !== 'not known') {
        entry.deadline = setTimeout(check, left > 0 ? Math.min(left, entry.delay) : entry.delay);
        entry.delay = Math.min(30000, entry.delay * 2);
      }
    }
    checking.set(row.press, entry);
    check();
  };
  window.addEventListener('online', refresh);
  window.addEventListener('pageshow', refresh);
  document.addEventListener('visibilitychange', refresh);
  document.addEventListener('agentdeck:answers-changed', refresh);
  function refresh() {
    if (!document.hidden) checking.forEach(function (entry) { entry.check(); });
  }
})();
