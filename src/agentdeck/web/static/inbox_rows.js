// An Inbox card opens in place (#5341; on its own page, `/inbox`, since #5349, and no longer
// on the front page): a tap opens it, a second tap shuts it, and one card is open at a time. What it shows is fetched when it opens (`/works/<id>/inbox`), so the
// page carries no forms; its answers go the existing ways, each with its stable action id.
//
// Keeping what is typed:
// - A live push never touches an open row: its link's `aria-expanded="true"` makes
//   `work_list.js` keep it and owe it the newer row, put in when it shuts; a push that no
//   longer lists the Work keeps it too, marked gone, and it leaves when it shuts.
// - A tap always shuts a row, except while a send from it is under way. The reply's words are
//   kept by the message box itself (`chat/shelf.js`), a question box's answers by its own
//   script (`chat/questions.js`, or `question_drafts.js` where the core is off).
// - Each opening has a number; a fetch that answers an older opening is dropped, and a send's
//   reply lands in a slot inside its own panel.
// A row marked `data-inbox` opens; the front page marks none.
(function () {
  'use strict';

  var opened = 0;

  function panelOf(row) { return row && row.querySelector(':scope > [data-fr-panel]'); }

  // A send under way: its row stays open until the deck answers, so its receipt or Retry
  // is seen, and its saved copy is never put back as if it had not gone.
  function sending(panel) {
    return Boolean(panel && panel.querySelector('form.htmx-request, .htmx-request'));
  }

  function shut(row) {
    var panel = panelOf(row);
    if (panel) panel.remove();
    // Either may have opened it: the head, or the card's own Later (#6113).
    Array.prototype.forEach.call(
      row.querySelectorAll(':scope > a.fr-body[aria-expanded], :scope > .ib-actions > [data-fr-later-card]'),
      function (opener) { opener.setAttribute('aria-expanded', 'false'); });
    row.classList.remove('fr-open');
    if (row.hasAttribute('data-fr-gone')) {
      // Gone, unless the Work came back while the row was held: then its newer row is owed.
      // In a list that keeps its place (the Inbox, #5349) it stays, greyed, until Tidy up.
      if (!row._agentdeckOwed) {
        var list = row.parentElement;
        if (!(list && list.hasAttribute('data-keep-place'))) row.remove();
        tidyLink();
        return;
      }
      unmarkGone(row);
    }
    if (window.AgentDeckRows) window.AgentDeckRows.settle(row);
    // A redraw kept back for its height stays owed when the card shuts: Tidy up offers it.
    tidyLink();
  }

  // Nothing moves on the Inbox but by the reader's tap (#5349): a card done with stays greyed,
  // saying what was done from here, and a new card waits (`work_list.js` keepPlace). One link
  // over the list shows them all: "Show N new", or "Tidy up" when none are new.
  var DID = {'Merge': 'Merged', 'Start agent': 'Start requested', 'Close issue': 'Issue closed',
    'Finish': 'Finished', 'Release': 'Released', 'Approve spec': 'Spec approved',
    'Merge when ready': 'Set to merge when ready', 'Withdraw': 'Withdrawn', 'Ship now': 'Shipping'};
  function didFor(form, button) {
    if (form.matches('form.fr-later')) return 'Put off';
    var text = (button && button.textContent || '').trim();
    return DID[text] || (text ? text : 'Done');
  }
  // Said only once the deck took the press: a refused or unanswered one did nothing.
  document.addEventListener('submit', function (e) {
    var form = e.target;
    var row = form && form.closest && form.closest('[data-keep-place] > article[data-work-id]');
    if (!row) return;
    form._frDid = didFor(form, e.submitter);
    form._frDidId = row.getAttribute('data-work-id');
    form._frDidButton = e.submitter || null;
    // Read now: the press disables the button while it goes, which can drop its focus.
    form._frDidFocused = !!e.submitter && document.activeElement === e.submitter;
  }, true);
  document.addEventListener('htmx:afterRequest', function (e) {
    var form = e.detail && e.detail.elt;
    var xhr = e.detail && e.detail.xhr;
    var list = inboxList();
    if (!form || !form._frDid || !list || !xhr || xhr.status < 200 || xhr.status >= 300) return;
    if (xhr.getResponseHeader('X-AgentDeck-Action-State') === 'refused') return;
    // An uncertain press may not have landed: the card must not claim it did.
    var body = xhr.responseText || '';
    if (/data-wd-receipt="(uncertain|refused)"/.test(body)) return;
    // The push may have swapped the row for a newer one before the answer came.
    var row = Array.prototype.find.call(list.querySelectorAll(':scope > article[data-work-id]'),
      function (el) { return el.getAttribute('data-work-id') === form._frDidId; });
    if (!row) return;
    window.agentdeckMarkDid(row, form._frDid);
    // Taken, the card shows it at once (#5383 keeper's check): shut, it greys in place with
    // what was done, as a done card does (app.css), an answer or a Later too; and the pressed
    // button of a Work action gives way to those words, open or shut, so it cannot be pressed
    // again before the deck's newer card comes, which a keep-place list may hold back until
    // Tidy up. Only the pressed node is marked so: a newer card the push put in before the
    // answer came shows what the deck says.
    var button = form._frDidButton;
    if (!button || !row.contains(button)) return;
    row.setAttribute('data-fr-taken', '');
    if (!form.matches('form[data-work-action]')) return;
    var said = document.createElement('span');
    said.className = 'fr-action fr-taken';
    said.textContent = '✓ ' + form._frDid;
    // A keyboard or screen-reader press keeps its place: the words take the focus, or on a
    // shut card, whose buttons are hidden now, its head.
    said.tabIndex = -1;
    button.replaceWith(said);
    if (!form._frDidFocused) return;
    said.focus();
    var head = row.querySelector('a.fr-body');
    if (document.activeElement !== said && head) head.focus();
  });

  function inboxList() { return document.querySelector('[data-keep-place]'); }
  function tidyLink() {
    var link = document.querySelector('[data-inbox-tidy]');
    var list = inboxList();
    if (!link || !list) return;
    var held = list.querySelectorAll('article[data-fr-held]').length;
    link.hidden = !differs(list);
    link.textContent = held ? 'Show ' + held + ' new' : 'Tidy up';
  }
  function keyOf(el) { return el.getAttribute('data-key') || el.getAttribute('data-work-id'); }
  function owes(el) {
    return !el.classList.contains('fr-open') && window.AgentDeckRows &&
      window.AgentDeckRows.mayApply(el, true);
  }
  // The one rule (#5349): the list on screen may differ from the latest push only in what the
  // reader has not yet asked to see, and Tidy up shows exactly when it does: a row (card or
  // heading) held back, a shut row kept greyed, a shut card owing a redraw, or the rows shown
  // out of the push's order. An open card is the reader's, so Tidy up leaves it be and shows
  // for it once it is shut.
  // A shut row kept greyed; a kept heading only while no open card still sits under it.
  function removable(el) {
    if (!el.hasAttribute('data-fr-gone') || el.classList.contains('fr-open') || owes(el)) return false;
    if (!el.matches('.ib-group')) return true;
    for (var next = el.nextElementSibling; next && !next.matches('.ib-group'); next = next.nextElementSibling) {
      if (next.classList.contains('fr-open')) return false;
    }
    return true;
  }
  function differs(list) {
    var rows = Array.prototype.slice.call(list.children);
    if (rows.some(function (el) {
      return el.hasAttribute('data-fr-held') || owes(el) ||
        removable(el);
    })) return true;
    var push = list._frPushOrder || [];
    var shown = rows.filter(function (el) {
      return !el.hidden && !el.hasAttribute('data-fr-gone') && push.indexOf(keyOf(el)) !== -1;
    }).map(keyOf);
    var wanted = push.filter(function (key) { return shown.indexOf(key) !== -1; });
    return shown.some(function (key, i) { return key !== wanted[i]; });
  }
  // Back to the push's order, so a card that changed group sits under its own heading; a row
  // the push no longer lists (an open one) stays after the row it followed.
  function reorder(list) {
    var byKey = new Map();
    Array.prototype.forEach.call(list.children, function (el) {
      if (keyOf(el)) byKey.set(keyOf(el), el);
    });
    var order = (list._frPushOrder || []).map(function (key) { return byKey.get(key); })
      .filter(function (el) { return el; });
    if (!order.length) return;
    var final = order.slice();
    var anchor = null;
    Array.prototype.forEach.call(list.children, function (el) {
      if (order.indexOf(el) !== -1) { anchor = el; return; }
      final.splice(anchor ? final.indexOf(anchor) + 1 : 0, 0, el);
      anchor = el;
    });
    final.forEach(function (el) { list.appendChild(el); });
  }
  function tidy() {
    var list = inboxList();
    if (!list) return;
    Array.prototype.slice.call(list.children).filter(removable).forEach(function (el) { el.remove(); });
    Array.prototype.slice.call(list.children).forEach(function (el) {
      if (owes(el)) window.AgentDeckRows.settle(el, true);
    });
    Array.prototype.forEach.call(list.querySelectorAll(':scope > [data-fr-held]'), function (el) {
      el.hidden = false;
      el.removeAttribute('data-fr-held');
    });
    reorder(list);
    tidyLink();
  }
  document.addEventListener('click', function (e) {
    var link = e.target.closest && e.target.closest('[data-inbox-tidy]');
    if (!link) return;
    e.preventDefault();
    tidy();
  });
  ['agentdeck:works-reconciled', 'htmx:afterRequest'].forEach(function (name) {
    document.addEventListener(name, tidyLink);
  });


  function unmarkGone(row) {
    row.removeAttribute('data-fr-gone');
    // Back, it is fresh: what was done before must not label a later, unrelated leave.
    row.removeAttribute('data-fr-did');
    row.removeAttribute('data-fr-taken');
    Array.prototype.forEach.call(row.querySelectorAll('[data-fr-did]'),
      function (line) { line.removeAttribute('data-fr-did'); });
    Array.prototype.forEach.call(row.querySelectorAll('.fr-panel-gone'), function (note) { note.remove(); });
  }

  // `opener` is the card's head, or its Later button (#6113), whose panel is only the times.
  function open(row, opener) {
    var link = row.querySelector('a.fr-body');
    var seq = ++opened;
    var panel = document.createElement('div');
    panel.className = 'fr-panel';
    panel.setAttribute('data-fr-panel', String(seq));
    if (opener !== link) panel.setAttribute('data-fr-later-panel', '');
    panel.innerHTML = '<p class="fr-panel-note">Loading…</p>';
    row.appendChild(panel);
    row.classList.add('fr-open');
    opener.setAttribute('aria-expanded', 'true');
    var url = link.getAttribute('href') + (opener === link ? '/inbox' : '/later');
    fetch(url, {headers: {'HX-Request': 'true'}, credentials: 'same-origin'}).then(function (res) {
      if (!res.ok) throw new Error(String(res.status));
      return res.text();
    }).then(function (html) {
      if (!panel.isConnected || panel.getAttribute('data-fr-panel') !== String(seq)) return;
      panel.innerHTML = html;
      if (window.htmx) htmx.process(panel);
      var times = panel.querySelector('form[data-fr-later]:not([hidden])');
      if (times) drawTimes(times);
      if (window.AgentDeckQuestionDrafts) window.AgentDeckQuestionDrafts.restoreWithin(panel);
      syncSend(panel);
    }).catch(function () {
      if (!panel.isConnected || panel.getAttribute('data-fr-panel') !== String(seq)) return;
      panel.innerHTML = '';
      var note = document.createElement('p');
      note.className = 'fr-panel-note';
      note.textContent = 'Could not load this Work. Tap ' + (opener === link ? 'the row' : 'Later') +
        ' to shut it, then again to retry, or ';
      var page = document.createElement('a');
      page.href = link.getAttribute('href');
      page.textContent = 'open its page';
      note.appendChild(page);
      panel.appendChild(note);
    });
  }

  document.addEventListener('click', function (e) {
    if (e.defaultPrevented) return;
    var link = e.target && e.target.closest ? e.target.closest(
      'article.fr[data-inbox] > a.fr-body, article.fr > .ib-actions > [data-fr-later-card]') : null;
    if (!link) return;
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    var row = link.closest('article.fr');
    if (row.classList.contains('fr-swiping')) return;
    e.preventDefault();
    // Before the phone's open-the-chat handler (#2512), which this tap replaces.
    e.stopPropagation();
    var mine = panelOf(row);
    if (mine) {
      if (!sending(mine)) shut(row);
      return;
    }
    var other = document.querySelector('article.fr > [data-fr-panel]');
    if (other) {
      if (sending(other)) return;
      shut(other.parentElement);
    }
    open(row, link);
  }, true);

  // Send stays off until there is an answer: typed text, or a picked option in a question box.
  function syncSend(scope) {
    Array.prototype.forEach.call(scope.querySelectorAll('[data-fr-panel] form'), function (form) {
      var answered = Array.prototype.some.call(form.querySelectorAll('textarea, input[type=text], input[type=password]'),
        function (box) { return box.value.trim() !== ''; }) ||
        Boolean(form.querySelector('input[type=radio]:checked, input[type=checkbox]:checked'));
      if (form.querySelector('fieldset')) {
        var kind = form.getAttribute('data-interaction-kind');
        if (kind === 'question' || kind === 'mcp_form') {
          var accept = form.querySelector('button[name=decision][value=accept]');
          if (accept) accept.disabled = !answered;
        }
      }
    });
  }

  ['input', 'change'].forEach(function (name) {
    document.addEventListener(name, function (e) {
      var panel = e.target && e.target.closest ? e.target.closest('[data-fr-panel]') : null;
      if (!panel) return;
      syncSend(panel.parentElement);
    });
  });
  document.addEventListener('htmx:afterSwap', function (e) {
    var panel = e.target && e.target.closest ? e.target.closest('[data-fr-panel]') : null;
    if (panel) syncSend(panel.parentElement);
  });
  // Later (#5341): the three times, each worked out on this phone's own clock when Later is
  // tapped and kept on its button, so the moment sent is the one the person read. One drawn
  // long enough ago to have passed is refused by the deck: open the row again.
  function laterMoment(pick, now) {
    if (pick === 'hours') return new Date(now.getTime() + 3 * 3600 * 1000);
    var at = new Date(now.getTime());
    at.setHours(8, 0, 0, 0);
    if (pick === 'tomorrow') at.setDate(at.getDate() + 1);
    else if (pick === 'monday') at.setDate(at.getDate() + ((8 - at.getDay()) % 7 || 7));
    else return null;
    return at;
  }
  function clock(at) {
    return ('0' + at.getHours()).slice(-2) + ':' + ('0' + at.getMinutes()).slice(-2);
  }
  document.addEventListener('click', function (e) {
    var opener = e.target && e.target.closest ? e.target.closest('[data-fr-later-open]') : null;
    var pick = e.target && e.target.closest ? e.target.closest('form[data-fr-later] .fr-later-pick') : null;
    if (pick) { pick.form._frPick = pick.value; pick.form._frAt = pick._frAt || null; }
    if (!opener) return;
    var form = opener.closest('[data-fr-panel]').querySelector('form[data-fr-later]');
    // While a press goes the times stay: its answer is drawn among them (#5592).
    if (!form || form.matches('.htmx-request') || form.querySelector('[data-fr-going]')) return;
    var show = form.hidden;
    form.hidden = !show;
    opener.setAttribute('aria-expanded', String(show));
    if (show) drawTimes(form);
  });
  function drawTimes(form) {
    var now = new Date();
    Array.prototype.forEach.call(form.querySelectorAll('.fr-later-pick'), function (button) {
      var at = laterMoment(button.value, now);
      button._frAt = at;
      button.querySelector('[data-fr-later-at]').textContent = at ? clock(at) : '';
    });
  }
  document.addEventListener('htmx:configRequest', function (e) {
    var form = e.detail && e.detail.elt;
    if (!form || !form.matches || !form.matches('form[data-fr-later]')) return;
    var at = form._frAt;
    if (!at) { e.preventDefault(); return; }
    e.detail.parameters.pick = form._frPick;
    e.detail.parameters.until = at.toISOString();
  });
  // The deck may take seconds to answer (it checks the Work first), so the pressed time says at
  // once that it is going (#5592); any ending puts its clock time back.
  function laterBusy(form, on) {
    if (on) form.querySelector('.fr-later-result').textContent = '';
    Array.prototype.forEach.call(form.querySelectorAll('.fr-later-pick'), function (button) {
      var going = on && button.value === form._frPick;
      button.toggleAttribute('data-fr-going', going);
      button.querySelector('[data-fr-later-at]').textContent =
        going ? 'Putting off…' : (button._frAt ? clock(button._frAt) : '');
    });
  }
  // Put off, the times and their opener go, so the receipt stands where they were, in sight,
  // and no second press is refused over it (#5592).
  function laterDone(form, panel) {
    // The card's own Later opened nothing else, so the card shuts and says "Put off" itself (#6113).
    var card = panel.parentElement;
    if (panel.hasAttribute('data-fr-later-panel')) {
      shut(card);
      if (form._frDidFocused && card.isConnected) card.querySelector('a.fr-body').focus({preventScroll: true});
      return;
    }
    var result = form.querySelector('.fr-later-result');
    var lost = document.activeElement === document.body || form.contains(document.activeElement);
    var picks = form.querySelector('fieldset');
    if (picks) picks.remove();
    var opener = panel.querySelector('[data-fr-later-open]');
    if (opener) opener.remove();
    if (form._frDidFocused && lost) result.focus({preventScroll: true});
  }

  document.addEventListener('htmx:afterRequest', function (e) {
    var form = e.detail && e.detail.elt;
    var panel = form && form.closest ? form.closest('[data-fr-panel]') : null;
    var onWork = !panel && form && form.closest && form.closest('[data-wd-questions]');
    if (!panel && !onWork) return;
    if (onWork) {
      // A Work page's box (#5400): unlocked, and a refusal says why, as a row's does.
      lock(form, false);
      var code = e.detail.xhr ? e.detail.xhr.status : 0;
      if (code >= 400 && code < 500) refused(form, e.detail.xhr, code === 409, true);
      else if (code === 0 || code === 504) unknown(form, e.detail.xhr);
      return;
    }
    var xhr = e.detail.xhr;
    var status = xhr ? xhr.status : 0;
    if (form.matches('form[data-fr-later]')) {
      laterBusy(form, false);
      if (status === 200) laterDone(form, panel);
      // A Later with no answer may have landed: say so, and offer no Retry. A new choice is a
      // new press, made from what the row shows now (the route refuses an older view).
      if (!(status >= 200 && status < 500)) {
        var result = form.querySelector('.fr-later-result');
        result.textContent = 'May have been put off; if so, the front page says Waiting until when.';
      } else if (status >= 400 && !/text\/html/.test(xhr.getResponseHeader('Content-Type') || '')) {
        // A JSON refusal is never drawn (`refusal_swap.js`): say it here (#5592).
        var why = detailOf(xhr);
        form.querySelector('.fr-later-result').textContent = 'Not put off' + (why ? ': ' + why : '') + '.';
      }
      return;
    }
    // A box that was answered is replaced by its receipt; any other end unlocks it. Its
    // saved answers are `question_drafts.js`'s, which prunes what an answer took.
    lock(form, false);
    // A box's refusal is JSON, which htmx does not draw: put its words in the box. A 409
    // is a box that moved on (no longer pending, changed, no longer open).
    if (status >= 400 && status < 500) refused(form, xhr, status === 409);
    // No reply, or one saying it may have landed: never "Not sent" (#5409 review).
    else if (status === 0 || status === 504) unknown(form, xhr);
    window.setTimeout(function () { syncSend(panel.parentElement); }, 0);
  });

  // A question box's choices are locked while its answer goes.
  // A box's lock covers every control in it, the Dismiss in a fieldset's legend too (a
  // disabled fieldset leaves its legend's buttons on). It goes on at beforeSend, after the
  // answer was read, and unlocking turns back on only what the lock turned off.
  function lock(form, on) {
    if (on) {
      Array.prototype.forEach.call(form.querySelectorAll('fieldset, button'), function (el) {
        if (el.disabled) return;
        el.disabled = true;
        el.setAttribute('data-fr-locked', '');
      });
    } else {
      Array.prototype.forEach.call(form.querySelectorAll('[data-fr-locked]'), function (el) {
        el.disabled = false;
        el.removeAttribute('data-fr-locked');
      });
    }
  }
  // On beforeSend, not beforeRequest: a request another handler cancels never locks.
  document.addEventListener('htmx:beforeSend', function (e) {
    var form = e.detail && e.detail.elt;
    // A Work page's question boxes (#5400) are scoped boxes too, locked the same way.
    if (!form || !form.closest || !form.closest('[data-fr-panel], [data-wd-questions]') || !form.matches('form')) return;
    // Later's own buttons are held by `hx-disabled-elt` alone, which every ending undoes.
    if (form.matches('form[data-fr-later]')) { laterBusy(form, true); return; }
    // A new try answers the last refusal: its words go, whatever this one ends in.
    var wrap = form.closest('[data-fr-box]');
    var note = wrap && wrap.querySelector('[data-fr-box-refused]');
    if (note) note.remove();
    lock(form, true);
  });

  function boxNote(form, text) {
    var wrap = form.closest('[data-fr-box]') || form.parentElement;
    var note = wrap.querySelector('[data-fr-box-refused]');
    if (!note) {
      note = document.createElement('p');
      note.className = 'fr-panel-note fr-panel-hold';
      note.setAttribute('data-fr-box-refused', '');
      note.setAttribute('role', 'status');
      wrap.insertBefore(note, wrap.firstChild);
    }
    note.textContent = text;
  }
  function detailOf(xhr) {
    var detail = '';
    try { detail = JSON.parse(xhr.responseText).detail || ''; } catch (err) { detail = ''; }
    return typeof detail === 'string' ? detail : '';
  }
  function refused(form, xhr, stale, onWork) {
    var detail = detailOf(xhr);
    boxNote(form, 'Not sent' + (detail ? ': ' + detail : '') + '.' +
      (stale ? (onWork ? ' Reload the page to see what it asks now.' :
        ' Tap the row to shut it, then open it again to see what it asks now.') : ''));
  }
  function unknown(form, xhr) {
    boxNote(form, (xhr && detailOf(xhr)) || 'Delivery unknown — check the chat before answering again');
  }

  window.AgentDeckInboxRows = {unmarkGone: unmarkGone};
})();
