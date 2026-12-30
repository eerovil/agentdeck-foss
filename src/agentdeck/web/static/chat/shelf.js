// What the chat page keeps on this device: the words in the box, and each press until the
// deck has it (#6735). Nothing else on the page touches the browser's storage.
//
// Every change of the box is a new *revision*, and a press spends its revision. Two tabs
// showing the same words hold the same revision, so only one of them can send it. A password
// is never kept: of a text with `/secret` in it, only what stands before that.
(function () {
  'use strict';

  var ns = window.AgentDeckChat = window.AgentDeckChat || {};
  var SECRET = /(^|[\s\ufeff])\/secret(?=[\s\ufeff]|$)/;


  ns.newId = function () {
    if (crypto.randomUUID) return crypto.randomUUID();
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), function (byte) {
      return byte.toString(16).padStart(2, '0');
    }).join('');
  };
  ns.hasSecret = function (text) { return SECRET.test(text); };

  function keepable(text) {
    var found = SECRET.exec(text);
    return found ? text.slice(0, found.index) : text;
  }

  // `failed` is called once, when the browser would not keep something.
  ns.Shelf = function (chat, failed) {
    var key = 'agentdeck-chat:' + chat;
    var memory = null;  // in place of the storage, once that has failed

    function empty() {
      return {draft: '', files: [], revision: '', spent: [], presses: {}, imports: []};
    }

    function read() {
      if (memory) return memory;
      try {
        var raw = localStorage.getItem(key);
        if (raw === null) return empty();
        var kept = JSON.parse(raw);
        if (typeof kept.draft !== 'string' || typeof kept.revision !== 'string' ||
            !Array.isArray(kept.spent) || !kept.presses || typeof kept.presses !== 'object' ||
            (kept.files !== undefined && !Array.isArray(kept.files)) ||
            (kept.imports !== undefined && !Array.isArray(kept.imports))) throw Error();
        return Object.assign(empty(), kept);
      } catch (_) {
        memory = empty();
        queueMicrotask(failed);
        return memory;
      }
    }

    // Only the lock holder reads and replaces the shared record. Never overwrite a record
    // we couldn't read, even if the browser lets us write again a moment later.
    function change(what) {
      function update() {
        var kept = read();
        var result = what(kept);
        if (result === false) return false;
        if (!memory) {
          try { localStorage.setItem(key, JSON.stringify(kept)); }
          catch (_) { memory = kept; failed(); }
        }
        return result;
      }
      if (navigator.locks) return navigator.locks.request(key, update);
      if (!memory) { memory = read(); queueMicrotask(failed); }
      return Promise.resolve(update());
    }

    return {
      read: read,
      append: function (words) {
        return change(function (kept) {
          if (ns.hasSecret(words)) return false;
          kept.draft = [kept.draft, words].filter(Boolean).join('\n\n');
          kept.revision = ns.newId();
          return true;
        }).then(function (done) { return done && !memory; });
      },
      importDraft: function (path, work, question, side) {
        var sources = [];
        if (path) sources.push('agentdeck:message-draft:' + path);
        if (path && path.endsWith('/side-chat/side-chat')) {
          sources.push('agentdeck:message-draft:' + path.slice(0, -10));
        }
        if (side) sources.push('agentdeck:message-draft:/sessions/' + side + '/inject');
        if (work) sources.push('agentdeck:row-draft:' + work);
        try {
          sources.forEach(function (source) {
            var raw = sessionStorage.getItem(source);
            if (!raw) return;
            var row = source.startsWith('agentdeck:row') && JSON.parse(raw);
            var field = 'reply:' + (question || '') + '|message';
            var imported = row ? source + ':' + field : source;
            var text = keepable(row ? (row[field] || [''])[0] : raw);
            if (!text) return;
            change(function (kept) {
              if (kept.imports.includes(imported)) return;
              if (kept.draft && kept.draft !== text || kept.files.length) return false;
              if (!kept.draft) { kept.draft = text; kept.revision = ns.newId(); }
              kept.imports.push(imported);
            }).then(function (done) {
              if (memory || done === false || sessionStorage.getItem(source) !== raw) return;
              if (row) {
                delete row[field];
                sessionStorage.setItem(source, JSON.stringify(row));
              } else sessionStorage.removeItem(source);
            }).catch(failed);
          });
        } catch (_) { failed(); }
        return change(function () { return false; });
      },
      isKey: function (other) { return other === key; },
      wasSpent: function (revision) {
        return read().spent.some(function (item) { return item[0] === revision; });
      },
      // The box as it is now. Gives the revision that a press of it spends.
      draft: function (text, files) {
        var revision = ns.newId();
        change(function (kept) { kept.files = files || []; kept.draft = keepable(text); kept.revision = revision; });
        return revision;
      },
      // A late upload only changes its own attachment, never another edit.
      completed: function (file, before) {
        var revision = ns.newId();
        change(function (kept) {
          var index = kept.files.findIndex(function (item) { return item.id === file.id && item.pending; });
          if (index < 0) return false;
          kept.files[index] = file;
          kept.revision = kept.revision === before ? revision : ns.newId();
        });
        return revision;
      },
      // One write: the words go from the box to a press. False when another tab was first.
      // A newer edit of another tab stays in the box.
      claim: function (revision, id, press) {
        return change(function (kept) {
          if (kept.spent.some(function (item) { return item[0] === revision; })) return false;
          kept.spent.push([revision, id]);
          kept.presses[id] = press;
          if (kept.revision === revision) {
            kept.draft = '';
            kept.files = [];
            kept.revision = ns.newId();
          }
          return true;
        });
      },
      restore: function (id, automatic, current) {
        return change(function (kept) {
          var press = kept.presses[id];
          if (!press || !press.refused || !current(kept) ||
              (automatic && (kept.draft || kept.files.length))) return false;
          kept.draft = [kept.draft, press.text].filter(Boolean).join('\n\n');
          kept.files = kept.files.concat(press.files || []);
          kept.revision = ns.newId();
          delete kept.presses[id];
          return true;
        });
      },
      closing: function (id) {
        return change(function (kept) { if (kept.presses[id]) kept.presses[id].closing = true; });
      },
      refused: function (id, reason) {
        change(function (kept) { if (kept.presses[id]) kept.presses[id].refused = reason; });
      },
      drop: function (id) {
        change(function (kept) { if (!(id in kept.presses)) return false; delete kept.presses[id]; });
      }
    };
  };
})();

// One entry per asking. The lock covers the comparison and the write across tabs.
// A spent revision remains spent even if another tab still has its old controls.
(function () {
  'use strict';
  var ns = window.AgentDeckChat;
  var prefix = 'agentdeck-answer:';
  ns.AnswerShelf = {
    read: function (key) {
      return JSON.parse(localStorage.getItem(prefix + key) || 'null');
    },
    list: function (chat) {
      return Object.keys(localStorage).filter(function (name) {
        return name.startsWith(prefix);
      }).map(function (name) {
        return ns.AnswerShelf.read(name.slice(prefix.length));
      }).filter(function (row) { return row && row.chat === chat; });
    },
    change: async function (key, edit) {
      return navigator.locks.request(prefix + key, function () {
        var row = edit(ns.AnswerShelf.read(key));
        if (row && !ns.hasSecret(JSON.stringify(row.fields || []))) {
          localStorage.setItem(prefix + key, JSON.stringify(row));
        }
        return row;
      });
    },
    // Only the old step drafts carry a print of the choices as well as a question id.
    importStep: function (form, fields) {
      var name = 'agentdeck:question-draft:step|' + form.dataset.answerSession;
      var old = JSON.parse(sessionStorage.getItem(name) || '{}');
      var found = false;
      fields.forEach(function (field) {
        var print = field.closest('fieldset').dataset.print;
        if (!print) return;
        var key = print + '|' + field.name.replace(/^pick:/, 'answer__').replace(/^text:/, 'other__');
        var value = old[key];
        if (typeof value === 'string' && !ns.hasSecret(value)) field.value = value;
        else if (Array.isArray(value)) field.checked = value.includes(field.value);
        else return;
        found = true;
      });
      if (found) {
        fields.forEach(function (field) {
          var print = field.closest('fieldset').dataset.print;
          delete old[print + '|' + field.name.replace(/^pick:/, 'answer__').replace(/^text:/, 'other__')];
        });
        sessionStorage.setItem(name, JSON.stringify(old));
      }
      return found;
    }
  };
})();
