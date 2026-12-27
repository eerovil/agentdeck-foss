// Hands-free voice mode for a chat (#3401).
//
// Two buttons, each on and off by a tap (#3540): 🎧 reads the agent's replies
// aloud, and the chat composer's 🎤 listens. Either works alone; voice mode is on
// while one of them is, and ends with both off. 🎧 tapped off turns 🎤 off too, so
// nothing keeps listening once reading aloud is off (#4025). A tap on 🎧 while something is
// being read only stops that reading, and 🎧 stays on (#3779). Only how 🎤 listens is kept on the
// device. Which of the two were on is kept for the tab while voice mode is on, so
// the next chat opened starts with them on again (#3548); 🎤 alone, with 🎧 off, only
// in the same chat, as on a reload (#4051).
//
// - The chat's side chat (#4349): voice mode follows the message box's Main / Side
//   switch, by a tap only. On Side chat the words go to the side chat with the same lines,
//   only its replies and notes are read, and "stop" stops nothing there; the main chat's
//   replies, status and question boxes wait, unheard, and are not read on the way back:
//   the next main message says what went unheard. A switch stops any reading and says
//   "Side chat." or "Main chat." while 🎧 is on. The fast agent stays the main chat's.
//
// It needs the deck's speech service (`data-host-speech`, #3409), and listens and
// speaks only through it: the page records the microphone, cuts each phrase at a
// pause and posts it to /api/speech/transcribe, which hears English and Finnish, and
// plays what /api/speech/say returns. That works in any browser that can record.
// The browser's own speech is never used (#3470): when the service cannot be
// reached, after a few retries, voice mode says so and turns off.
//
// - Speaking Finnish: the next message asks the agent to answer in Finnish
//   (`data-voice-line-fi`). The words decide, not only the host's guess at the
//   sound: English words the host took for Finnish ask for no Finnish (#3417).
// - An owner who always speaks Finnish (`data-voice-language="fi"`, the
//   `[speech] language = "fi"` setting): every message asks for a Finnish answer
//   and the Finnish voice reads everything, English words and all (#3525), except a
//   question box written in English (#3572) or a reply clearly in English (#3875),
//   read with the English voice. The deck's own messages ask for a Finnish answer
//   too while voice mode is on (`voice_mode.deck_line`, #3875).
// - Each spoken paragraph is read with the voice of the language it is written
//   in, whatever was heard since; words that do not tell use the language the
//   message asked for (#3417).
//
// - The agent decides what is spoken. Every message sent while voice mode is on
//   carries one instruction line (rendered into `data-voice-line` from
//   `agentdeck.voice_mode.VOICE_LINE`, which the transcript hides again) asking it
//   to open its reply with a paragraph starting "🔊". When the turn ends, only that
//   paragraph is read. A reply without one is read as its first prose paragraph,
//   cleaned of URLs and paths and cut short, then "More on screen."
// - Before its first tool call the same line asks for a short note starting "🔊" (#4544). A
//   reply that opens with one while the agent still works is read at once, once
//   per turn: any later one waits for the turn's end like any reply (#3407).
//   It does not open a microphone that already gave up listening: that opens on
//   its own only after the turn's reply (#3456).
// - A message sent while the chat holds something not read aloud — a reply that
//   landed while the person spoke, or a turn this page did not start (a wake, say) —
//   also carries `data-voice-unheard` (`agentdeck.voice_mode.UNHEARD_LINE`) naming
//   the last 🔊 line read aloud, so the agent does not take a "yes" as the answer to
//   a question the person never heard (#3520). What was unheard is taken when the
//   phrase ends, before the fast agent's answer, and no reply or note is read until
//   the words are sent, so one that lands meanwhile still counts; a reply or note
//   stopped before its end, by talking over it, a tap or anything else, counts as
//   not heard, and the line says how many of its sentences played to their end, so
//   the agent repeats only what matters rather than the whole reply (#5139); a turn
//   already running when voice mode turns on counts as unheard. A
//   message queued behind a turn this page did not start carries it too, a false
//   alarm accepted for safety. A finished turn's reply still unread when such a
//   message goes is then not read at all (#3771): the line asks the agent to say
//   again what the person needs of it, so it would otherwise be heard twice. A
//   spoken message that is only a yes or a no also
//   carries `data-voice-short`: a phantom "Yeah." from noise once nearly paused a
//   running batch, so the agent confirms before acting on one.
// - A fast agent talks for the chat (#3444). What was heard goes to it first
//   (`/api/voice/heard`, a Haiku process per chat in `agentdeck.voice_helper`): it
//   answers at once in the chat's voice ("Starting on the login bug.") and gives
//   back the words with speech-recognition mistakes fixed, which the composer then
//   sends. Plain noise it drops. Its memory is only what was said by voice, so the
//   page tells it each 🔊 line it read aloud since. With no answer in time the
//   words are sent as heard.
// - Words Whisper doubted reach the fast agent and the chat as "[unsure: …]"
//   (#3817), so the agent can ask what was meant rather than act on a guess. The
//   host names them by segment, and the page keeps where they sit in the words
//   heard (`v.doubts`, [start, end] pairs), so the same words said twice are told
//   apart. The page's own checks (the wake word, "stop", an echo of the reading)
//   read the words unmarked; only the copy that is asked about and sent is marked.
//   A doubted answer to a question box picks nothing: it is asked for again, by the
//   owner's decision on #3817. Voice mode's own commands ("stop", "cancel", "stop
//   listening") still act when doubted, by the owner's decision on its review: they
//   often score low yet are right, and an ignored real "stop" is worse.
// - The fast agent waits for the chat to speak (#3799): nothing is said at a send
//   but its tone. When the chat says nothing aloud for 5 s after a send while it
//   works, the fast agent says in one sentence what the agent is doing, from the
//   steps the transcript shows (`/api/voice/narrate`); with nothing from it, its
//   own line for the phrase or "Got it, working on it." (Finnish when the message
//   asked for Finnish). After that, every 30 s with nothing said while the agent
//   works brings one more such line, or "Still working on it." when it sees
//   nothing new. A question box being read counts as the chat speaking. The voice
//   log is told which of its lines were really said.
// - Voice mode's beeps are loud enough to hear across a kitchen (the owner's ask
//   on #4364). The soft tick it played every 5 s while the agent worked was taken
//   out again on the owner's word (#4513). A phrase the deck has not answered in
//   5 s beeps low (220 Hz) as its bubble says "Still making out your words…", and
//   again every 15 s while that lasts (#4981): a network stall once held a phrase
//   for over a minute with nothing heard.
// - Sooner after the person stops talking (#3765): a phrase goes to the host after
//   0.3 s of quiet, while the 0.8 s pause that ends it runs (#4923), and that result is
//   dropped if sound comes back first. Soft words, such as a sentence's quieter
//   end, are no pause for up to 2 s after full-level speech: they keep the phrase
//   going (#4026). The fast agent is asked as soon as the words
//   come back, not when they are sent a second later, and its answer is thrown
//   away if more words join the phrase; the next ask names it (`drop`), so the fast
//   agent forgets it. The short "Mm." that once played while it answered was
//   removed by the owner's decision on #3780. How long after the end of speech the
//   words, the send, the press of Send, the reply on the page and the first voice
//   came is saved in the voice log, which adds the host's own share (the chat taking
//   the message, its first answer) and shows a median and slowest (#4360).
// - Listening for a message: two seconds of silence after speech sends what
//   was heard through the composer's own Send, so it queues, steers and is refused
//   exactly like a typed message. "cancel" alone discards it. Through the host,
//   sound starting again holds the send back, but a cough or a fan does not hold it
//   for good: sound that brings back no words lets it go once it was due (a second
//   after the last words), and sound still going on after 2 s is checked for words
//   then (#3449).
// - Words that stop mid-thought wait for the rest (#3934): the fast agent marks them
//   MORE ("meillä on kolme vaihtoehtoa", a sentence cut off after "että"), or Whisper
//   ends them with "…". They are not sent: listening goes on with the words kept, and
//   they go only after 6 s of quiet, so a thinking pause no longer sends half a
//   thought; words said meanwhile join the same message. Finished words still go a
//   second after they come back, with the same tone and "Heard" as before.
// - A fragment is noise (#3934): with Finnish pinned, a message phrase with under
//   1 s of speech whose words read as English, with one of English's own small
//   words, is no words ("Peace on you.", "Korea Any."), unless it is a short
//   answer, a command or a number; "Ootko?" and "Back." still go.
// - Listening while the agent works, "stop" alone presses Stop, and anything else is
//   sent as a follow-up.
// - Any listening with no words for 15 s (`[speech] idle_listen_seconds`, #3424; 8 s
//   where After replies opened it, #5628) gives up with a low tone. With 🎧 off 🎤 then
//   turns off (#4201); with 🎧 on, through the host it waits for "Hey Jarvis" (#3425, #3476) until voice mode is
//   turned off: each phrase still goes to the host, but only one with "Hey Jarvis"
//   in it is acted on. The words after it are
//   sent as above; "Hey Jarvis" alone beeps and listens (#3781). A reply that lands
//   while a phrase the name woke goes on is not read over it (#4960): the words go
//   with the line saying it went unheard, as words said while listening do. Who hears the wake
//   word is `data-voice-wake` (`[speech] wake`): 'detector' asks the host's wake
//   word detector first and has Whisper transcribe only a phrase it woke on;
//   'shadow' lets Whisper decide as before and only logs the detector's answer
//   beside it, so the two can be compared; 'whisper' is Whisper alone. Nothing heard while waiting
//   is written into the draft. The page has to stay open and on screen, as for any
//   listening. On a question box it rests instead: replies are still read, and a
//   tap on 🎤 answers.
// - A question box is asked one question at a time with numbered options; "option
//   two", "one and three" or an option's own words pick, and the box's own Submit
//   sends it. Other words pick nothing (#4927): they go in the box's own answer field
//   marked `voice_free`, and the deck tells the agent they are not a choice, so "what
//   do you think?" is answered and the question asked again in speech. While voice
//   mode is on the deck turns down any new question box, and the agent asks in
//   speech. A secret question is never read: "Answer on screen." With 🎧 on, the
//   answer asks the agent for a 🔊 line saying it back (#3876), as a message would.
// - Reading with the host's voice in Jarvis, "Hey Jarvis" stops it (#3426, #3798) and
//   the words after it start the person's message; "stop" after it only stops it.
// - The screen is kept awake while voice mode is on; a tap on either button resumes
//   a paused voice mode. With 🎧 off nothing is said, voice mode's own lines
//   included, and messages ask for no 🔊 line.
// - 🎤 starts in Jarvis (#3787, the owner's version F of the live prototype):
//   only phrases with "Hey Jarvis" count, talking over a reading does not stop it,
//   and a question box needs the name or a tap. A tap is "talk now": from off
//   (🎤 turns on in Jarvis), while it waits for the name or while a reply is read,
//   it listens for one message and then waits for the name again. A tap while it
//   listens stops listening at once (#4201): no sound after it is heard, the bubble
//   says "Sending…", what was heard is sent, and it goes to Jarvis. Jarvis is voice
//   mode's only (#4201): with 🎧 off, 🎤 turns off where it would wait for the name,
//   letting go of the microphone (at the tap, for a tap), and its menu has no
//   Jarvis. A long press opens a menu of Jarvis, After replies and Off. "lopeta
//   kuuntelu" said alone goes back to waiting for the name. The choice is carried to the next chat
//   in the tab like 🎧 and 🎤, never kept on the device: a new voice mode starts in
//   Jarvis. Plain dictation is gone from the chat composer; New work and new chat
//   forms still dictate (composer_speech.js).
// - After replies (#5628) took the place of Always, which took all talk for messages:
//   it is Jarvis, the microphone open for the name the whole time, and once the agent
//   has spoken it also listens openly for 8 s without words, with nobody calling it:
//   after the turn's end, a reply read while a new turn already runs, or a question box.
//   Words said in that time are heard out and sent. Picking it turns 🎧 on too.
// - Listening is told by ear (#5628): a high beep when it starts (880), and again when
//   words were heard but let go of, so the owner says them again; a low one (330) when it
//   ends with nothing sent, the sent beep (660) when they went. Each is in the voice log.
// - Jumping between chats (#3816, #3857): any chat can move its page to another chat
//   (chat_jump.js), and voice mode carries on there. With voice mode on, the move waits
//   until that chat's turn has ended and its reply was read, so that is heard first
//   (`AgentDeckVoiceJump`). In any other chat the fast agent spots an ask to go back to
//   the deck chat, in any words, and the page opens it without sending the words. The
//   chat arrived in is named aloud ("Now in: Deck chat."). Any other chat opened with
//   voice mode on starts it in silence: "Voice mode on." is said only for a tap (#4007).
// - It goes on speaking and listening with the page hidden (#3408), and the page's
//   live stream stays open for it. Where the browser will not do one of them there,
//   it pauses as before and the bubble says which; a tap reads a reply that
//   arrived meanwhile, then listens.
(function () {
  'use strict';

  var Context = window.AudioContext || window.webkitAudioContext;
  var canRecord = !!(Context && navigator.mediaDevices && navigator.mediaDevices.getUserMedia);
  var shared = window.AgentDeckDictation;
  // The deck chat's voice conversation (#5767, voice_talk.js), which runs instead of this.
  var conversation = window.AgentDeckVoiceTalk;
  function conversing() { return !!(conversation && conversation.on()); }
  if (!shared || !canRecord) return;
  // 🎧 shows only where the deck has a speech service and the browser can record.
  document.documentElement.classList.add('voice-recordable');

  // Words waiting to be sent, or still being said, hold back a reply or note this long.
  var SEND_AFTER_MS = 2000;
  // Listening with no words heard for this long rests (#3424); the page's
  // `data-voice-idle-seconds` (`[speech] idle_listen_seconds`) overrides it.
  var IDLE_LISTEN_MS = 15000;
  // After replies: how long it listens by itself after a reply with no words
  // (#5628), or the idle spell above when that is shorter.
  var AFTER_REPLY_MS = 8000;
  // The final reply can land a moment after the status leaves "thinking": a turn
  // ended with no reply of its own on the page yet waits this long for it. One whose
  // reply is already there is read at once (#4543).
  var REPLY_SETTLE_MS = 1200;
  var REPLY_WAIT_MAX_MS = 4000;
  var SPOKEN_MAX_CHARS = 600;
  // A listener that ends this soon having heard no sound at all, or whose microphone
  // stopped sending samples (`stalled`), is one that would not run (a broken
  // microphone or recognizer); more than QUICK_ENDS_ALLOWED in a row stops listening. One that heard any sound worked, however short (a clatter the
  // detector turned away in 60 ms), and starts the count again: before, a kitchen
  // waiting hours for the name gave up after any four clatters.
  var QUICK_END_MS = 1000;
  var QUICK_ENDS_ALLOWED = 3;
  var MARK = '🔊';  // 🔊
  var ACK = { en: 'Got it, working on it.', fi: 'Selvä, työn alla.' };
  // A long quiet spell where the fast agent sees nothing new to say (#3799): the work
  // is still going, and that much is true.
  var STILL = { en: 'Still working on it.', fi: 'Yhä työn alla.' };
  // What voice mode itself says, in Finnish for an owner who speaks only that (#3525).
  var SAID = {
    en: {
      on: 'Voice mode on.', onScreen: 'Answer on screen.',
      secret: 'This question needs a secret.', number: 'Please say an option number.',
      option: 'Option', more: 'More on screen.', reply: 'The reply is on screen.',
      room: 'OK, only after Hey Jarvis.', now: 'Now in:',
      again: 'I did not catch that. Please say it again.',
      notSent: 'Not sent. It is on screen.',
      toSide: 'Side chat.', toMain: 'Main chat.'
    },
    fi: {
      on: 'Äänitila päällä.', onScreen: 'Vastaa ruudulla.',
      secret: 'Tähän kysymykseen tarvitaan salaisuus.', number: 'Sano vaihtoehdon numero.',
      option: 'Vaihtoehto', more: 'Lisää ruudulla.', reply: 'Vastaus on ruudulla.',
      room: 'Selvä, vain Hey Jarvis.', now: 'Nyt:',
      again: 'En saanut selvää. Sano uudelleen.',
      notSent: 'Ei lähetetty. Se on ruudulla.',
      toSide: 'Sivukeskustelu.', toMain: 'Pääkeskustelu.'
    }
  };
  // The fast agent answers in about a second; past this the words go as heard.
  var FAST_WAIT_MS = 6500;
  // The chat silent this long after a send, or this long while it works, has the
  // fast agent say what it is doing (#3799); `data-voice-quiet-seconds` ("5 30")
  // overrides both.
  var NARRATE_FIRST_MS = 5000;
  var NARRATE_EVERY_MS = 30000;
  // A send whose turn has not started by then is not waited on any more.
  var NARRATE_GIVE_UP_MS = 60000;
  // The 🔊 lines read aloud that the fast agent is told with the next phrase.
  var ALOUD_KEPT = 5;
  // Host listening: a phrase ends after this much quiet, and is sent this long after
  // its words come back unless speech starts again. The pause is counted in whole
  // chunks, so it runs to the next one (about 0.85 s at 48 kHz). It was 0.6 s for a
  // day (#4901); a pause to think cut the message, so it is back to 0.8 s (#4923).
  var HOST_PAUSE_MS = 800;
  var HOST_SEND_AFTER_MS = 1000;
  // Words that stop mid-thought, by the fast agent's MORE or Whisper's own "…", wait
  // this long in quiet for the rest, still listening (#3934, the owner's choice).
  var HOST_MORE_MS = 6000;
  var TRAILS_OFF = /(?:\.\.\.|…)\s*$/;
  // The phrase goes to the host after this much quiet, inside the pause (#3765).
  var HOST_EARLY_MS = 300;
  // Soft sound under half the speaker's level keeps a phrase going this long after
  // its last full-level sound (#4026): a sentence's quiet end, not a radio after it.
  var HOST_SOFT_MS = 2000;
  // The chat's first spoken line this long after a send is not the phrase's any more
  // (#4360: a quick question's answer, not a long piece of work's).
  var VOICE_TIMED_MS = 60000;
  var HOST_NO_SPEECH_MS = 8000;
  var HOST_PHRASE_MAX_MS = 28000;
  // "Hey Jarvis" with a sentence after it in the same breath (#4804): sound going on
  // at least SAID_AFTER_NAME_MS past the name, its closing pause left out, is a
  // message, and the whole phrase goes to Whisper as before #4788. Shorter is the
  // name alone, which Whisper wrote as "Harvest.", so it listens for the next phrase.
  // Measured from the stream's crossing when it names one; else the name is taken
  // to end NAME_ENDS_MS into the phrase, which starts with a little sound before it.
  // The owner's name alone ran 0.9 to 1.8 s with its pause; three sentences lost on
  // 27 Nov ran 5 to 14 s past the name.
  var SAID_AFTER_NAME_MS = 1500;
  var NAME_ENDS_MS = 1200;
  // A phrase starts with the sound just before the chunk the level gate opened on:
  // 4 chunks (0.34 s), except while it waits for the name, when it is WAKE_BEFORE_MS
  // (#4824). Said at a normal voice from about 1 m, "Hey" is often under the gate and
  // only "Jarvis" opens it, and the detector, reset for each phrase, then never hears
  // "Hey": on 79 real wakes turned down to a normal voice's level, cutting 0.3 s off
  // the start woke 32 instead of 61; with the sound before it kept, 66. A clip's name ends
  // that much later in it too (NAME_ENDS_MS is for 4 chunks before).
  var BEFORE_CHUNKS = 4;
  var WAKE_BEFORE_MS = 1300;
  // Loud noise is told from talk by the host (#4645): past TALK_FROM_MS a phrase's last
  // TALK_TAIL_MS are asked about every TALK_CHECK_MS, and no speech in them ends it.
  var TALK_FROM_MS = 3000;
  var TALK_TAIL_MS = 2000;
  var TALK_CHECK_MS = 1500;
  var TALK_CARRY_MS = 600;
  // A phrase about to end on a pause asks the host first whether the pause holds
  // speech (#4789): in a car the owner's quieter words sat at the road noise's level,
  // even filtered, and the level took them for a pause and cut the sentence. A pause
  // with no chunk over PAUSE_SOUND_LINE is plain silence and ends unasked. An answer
  // not back in PAUSE_CHECK_MS ends the phrase as before; a "no" with more audio
  // after its window asks about the newest, up to PAUSE_ROUNDS times.
  var PAUSE_SOUND_LINE = 0.005;
  var PAUSE_CHECK_MS = 700;
  var PAUSE_ROUNDS = 3;
  var HOST_STALL_MS = 3000;
  // Sound that starts while words wait to be sent holds the send back; after this
  // long the sound so far is checked, and with no words in it the send goes (#3449).
  var HOST_HOLD_CHECK_MS = 2000;
  // A crashed speech service is started again by its socket on the next request
  // (#3424): retry after these waits before voice mode turns off.
  var HOST_RETRY_MS = [1500, 3000, 6000];
  // A request the deck has not answered in this long is given up and sent again, as
  // a dropped one is: a deck that stalls must not leave the page waiting for good
  // while the bubble still says "Listening…" (#3969).
  var HOST_ANSWER_MS = 30000;
  // A phrase not back after this many seconds says the page is waiting (#3969).
  var HOST_WAIT_SHOWN_S = 5;
  var WAITING_FOR_DECK = 'Still making out your words…';
  // That wait is heard too, not only shown (#4981): a low beep when it starts and
  // again every so often while it lasts, as a stalled network once left the owner a
  // silent minute with the phone out of sight. Played locally, so it needs no
  // network; one clock for all of a listener's requests, so several waiting at once
  // beep once.
  var WAIT_TONE = 220;
  var WAIT_TONE_EVERY_MS = 15000;
  // A phrase spoken while the service loads its model (just started at login or
  // after a crash) waits for it, saying so, rather than voice mode turning off: a
  // phrase that fails while the service says it is loading is sent again after
  // this wait, this many times (#3766).
  var LOADING_MODEL = 'Loading speech model…';
  var LOADING_RETRY_MS = 2000;
  var LOADING_RETRIES = 10;
  // The wake word: "Hey Jarvis" on every page, unless the page's voice control names
  // another with `data-voice-wake-word` ("alexa"), so two devices
  // in one house do not wake on each other's word. `word` is what the detector is
  // asked for; `re` is how Whisper writes it.
  var WAKE_WORDS = {
    jarvis: {
      word: 'jarvis', name: 'Hey Jarvis',
      // How Whisper writes "Hey Jarvis" (#3476): "Hey, Jarvis.", "Hi Jarvis!", "Hei Jarvis".
      re: /\b(?:hey|hei|hay|hi|hai|a)[\s,.!-]*(?:jarvis|jarvi|javis|jarves|jarvus)\b[\s,.!?:;-]*/i,
      // "Ei tarvis" is Finnish for "no need", so "Tarvis" is the name only after a greeting.
      calls: calls('hey|hei|hay|hi|hai|h', '(?:j|ch)ar[vb][ieu]s|javis',
        'jarvi|tarvis|travis|darvis|garvis|harvis')
    },
    alexa: {
      word: 'alexa', name: 'Alexa',
      re: /\b(?:alexa|aleksa|alexia|alexis|alekza|elexa)\b[\s,.!?:;-]*/i,
      calls: calls('hey|hei|hi', 'alexa|aleksa|alexia|alexis|alekza|elexa', '')
    }
  };
  // How a call may be misspelt (#4645), one list for all three: `woke`, the start of a
  // phrase the detector woke on; `starts` and `ends`, a call around words said while it
  // listens. Whisper writes "Hei" as "Ei" (no): there, and for a bare name, the name must
  // stand alone or before a mark, so "Jarvis on rikki" and
  // "Ei Jarvis vaan" stay words.
  function calls(greetings, names, greeted) {
    var gap = '[\\s,.!-]*';
    var after = '\\b[\\s,.!?:;-]*';
    var apart = '\\b(?=\\s*(?:[,.!?:;]+(?:\\s|$)|$))[\\s,.!?:;-]*';
    var any = '(?:' + names + (greeted ? '|' + greeted : '') + ')';
    var plain = '(?:a' + gap + any + '|(?:ei' + gap + ')?(?:' + names + '))';
    var full = '(?:' + greetings + ')' + gap + any;
    return {
      woke: new RegExp('^\\s*(?:(?:' + full + '|' + plain + ')' + after + ')+', 'i'),
      starts: new RegExp('^\\s*(?:' + full + after + '|' + plain + apart + ')+', 'i'),
      ends: new RegExp('(?:\\b(?:' + full + '|ei' + gap + '(?:' + names + '))' + after + ')+$', 'i')
    };
  }
  function wakeWord() {
    var control = document.querySelector('[data-voice-wake-word]');
    return WAKE_WORDS[control && control.getAttribute('data-voice-wake-word')] || WAKE_WORDS.jarvis;
  }
  // Where `text` holds the wake word, as a regex match. `woke`: the detector heard it,
  // so a name Whisper misspelt at the start counts too (#4645).
  function findName(text, woke) {
    return (woke && wakeWord().calls.woke.exec(text)) || wakeWord().re.exec(text);
  }
  function wakeName(text) { return text.replace(/Hey Jarvis/g, wakeWord().name); }
  // While it waits for the wake word no bubble shows: the hint covered the message box
  // and told the owner nothing new (#4355). 🎤's own title still names the word.
  function waitingLine() { return ''; }
  // A kiosk's night (`data-voice-quiet-hours`, "21:00-07:00", local time): it does
  // not wait for the wake word, so nothing heard goes to the detector or Whisper;
  // a tap on 🎤 still listens for one message (#4368). The ends as [from, to, "07:00"].
  function quietHours() {
    var control = document.querySelector('[data-voice-quiet-hours]');
    var ends = control && /^(\d\d):(\d\d)-(\d\d):(\d\d)$/.exec(
      control.getAttribute('data-voice-quiet-hours'));
    if (!ends) return null;
    return [+ends[1] * 60 + +ends[2], +ends[3] * 60 + +ends[4], ends[3] + ':' + ends[4]];
  }
  // The ms from now until the clock next shows `minute` (of the day).
  function untilMinute(minute) {
    var now = new Date();
    var at = now.getHours() * 60 + now.getMinutes();
    var minutes = (minute - at + 1440) % 1440 || 1440;
    return minutes * 60000 - now.getSeconds() * 1000 - now.getMilliseconds();
  }
  function quietNow(hours) {
    var now = new Date();
    var at = now.getHours() * 60 + now.getMinutes();
    return hours[0] < hours[1] ? at >= hours[0] && at < hours[1] : at >= hours[0] || at < hours[1];
  }
  function quietNight() {
    var night = quietHours();
    return !!night && quietNow(night);
  }
  var QUIET_LINE = {
    en: 'Quiet until {to} · tap 🎤 to talk',
    fi: 'Hiljaista klo {to} asti · napauta 🎤 puhuaksesi'
  };
  // The language of the last words the host made out, for the host's own hearing of
  // a wake (#4372), as for any phrase; nothing before the first.
  function langQuery(v) { return v.heardLang ? '&language=' + v.heardLang : ''; }
  // Asked of the detector with every phrase; nothing for the default.
  function wakeQuery() {
    var word = wakeWord().word;
    return word === 'jarvis' ? '' : '&word=' + word;
  }
  // The device-kept mode of #3540, cleared on load (#3787).
  var OLD_LISTEN_KEY = 'agentdeck.voiceListenMode';
  // With 🎧 off there is no Jarvis (#4201): 🎤 listens for one message. After replies
  // is still offered, and turns 🎧 on (#5628).
  var MIC_TITLE = {
    off: 'Tap to talk · hold for Jarvis, After replies or Off',
    plain: 'Tap to talk · hold for After replies or Off',
    listening: 'Listening · tap when done · hold for the menu',
    waiting: 'Waiting for “Hey Jarvis” · tap to talk · hold for the menu'
  };
  // 🎧 and 🎤 as they were in the chat left, for the next one opened (#3548).
  var CARRY_KEY = 'agentdeck.voiceCarry';
  // The chat a jump moves to, named aloud on arriving there (#3816).
  var ARRIVE_KEY = 'agentdeck.voiceArrive';
  // A deck chat jump still waiting for its turn's reply this long goes anyway.
  var JUMP_WAIT_MS = 90000;
  // A carried voice mode whose audio the browser will not start without a tap.
  var CARRY_PAUSED = 'Voice mode paused · tap 🎧 to go on';
  var CARRY_START_MS = 1000;
  // How often a kiosk paused so tries its sound again (#4684).
  var CARRY_RETRY_MS = 2000;
  var TAP_TO_ANSWER = 'Answer on screen · tap 🎤 to answer';
  // Said alone, it switches 🎤 to Jarvis (#3540, #3787).
  var ROOM_PHRASE = /^(?:(?:lopeta|lopetta|lopettaa) kuuntel\w*|älä kuuntele|stop listening)$/;

  // Hidden, speech that makes no progress for this long, plus 0.1 s a character
  // of what it reads, has been stopped by the browser.
  var HIDDEN_SPEAK_STALL_MS = 4000;
  var STALL_MS_PER_CHAR = 100;

  // Short enough for a phone's bubble; a tap resumes, as from any pause.
  var BACKGROUND = {
    listen: 'Paused · can’t listen in background',
    speak: 'Paused · can’t speak in background',
    frozen: 'Paused · tab stopped in background',
    headphones: 'Paused · no headphones in background'
  };
  // Inside the Android app with headphones, a background stop is never a pause
  // (#4904): voice mode says so and starts again by itself, at once after a freeze,
  // else after 2 s, doubling with each stop in a row up to 30 s, so a phone that
  // keeps refusing is asked again ever more slowly but never left for a tap.
  var APP_RETRY_MS = 2000;
  var APP_RETRY_MAX_MS = 30000;
  var APP_RETRYING = 'Background stopped voice · starting again';

  var NUMBER_WORDS = {
    one: 1, first: 1, won: 1, two: 2, second: 2, to: 2, too: 2, three: 3, third: 3,
    four: 4, fourth: 4, for: 4, five: 5, fifth: 5, six: 6, sixth: 6, seven: 7,
    seventh: 7, eight: 8, eighth: 8, nine: 9, ninth: 9, ten: 10, tenth: 10,
    yksi: 1, ykkönen: 1, ensimmäinen: 1, kaksi: 2, kakkonen: 2, toinen: 2, kolme: 3,
    kolmonen: 3, kolmas: 3, neljä: 4, nelonen: 4, neljäs: 4, viisi: 5, vitonen: 5,
    viides: 5, kuusi: 6, seitsemän: 7, kahdeksan: 8, yhdeksän: 9, kymmenen: 10
  };

  var UNREACHABLE = 'Speech service unreachable';

  // The one voice-mode state on the page, or null when it is off.
  var voice = null;

  // Inside the Android app (#4860), voice goes on with the app in the background only
  // while headphones are connected. The app decides and sends its answer as the
  // `agentdeck-app-background-voice` event, `{allowed, seq}`; the page acknowledges
  // each one on its console, where the app reads it, and the app stops the page
  // itself when a `false` goes unacknowledged, and resends a `true` until it is.
  // Until the first answer an automatic start (`carryOn`) waits; a `false` keeps
  // every automatic listen and reading from starting and pauses running voice mode
  // with its microphone closed (`background`). The answer decides alone: a `true`,
  // headphones back, resumes that pause by itself as a tap would, reading the reply
  // it missed. A pause already there for another reason only has its microphone
  // closed and waits for its tap, as does a carry-on whose sound will not start.
  // Outside the app (no marker in the user agent) nothing changes.
  var app = { inApp: / AgentDeckApp\b/.test(navigator.userAgent), allowed: null, held: [] };
  function appAllowsVoice() { return !app.inApp || app.allowed === true; }
  // In the app, which says voice may go on: background stops start again (#4904).
  function appHeadphones() { return app.inApp && app.allowed === true; }
  document.addEventListener('agentdeck-app-background-voice', function (event) {
    var detail = event.detail || {};
    // Only a `true` after a `false` (or the first) brings headphones back: the app
    // repeats a `true` on any audio-device change, which must not cut a retry's
    // wait short (#4904).
    var back = app.allowed !== true;
    app.allowed = detail.allowed === true;
    var v = voice;
    // A carry-on still waiting on its sound reads the answer itself when it starts.
    if (!v) { /* voice mode off */ }
    else if (!app.allowed && v.mode !== 'resting' && !v.carrying) background(v, 'headphones');
    else if (!app.allowed) {
      closeMicrophone(v);
      // A background stop starting again waits for headphones now (#4904).
      if (v.headphonesPaused) showStatus(BACKGROUND.headphones);
    }
    else if (back && v.headphonesPaused && (paused(v) || v.appRetrying)) resumeFromPause(v);
    keepAwake();
    console.log('agentdeck-app-ack:' + detail.seq);
    var held = app.held;
    app.held = [];
    held.forEach(function (fn) { fn(); });
  });
  if (app.inApp) console.log('agentdeck-app-voice-ready');

  // An AirPods press (#5003), in the Android app only: whenever voice mode is on, a
  // press means "listen to me now, for one message", in place of "Hey Jarvis". The
  // page tells the app on its console while it wants presses; the app takes the
  // play/pause key only while earbuds play, and sends each press once as
  // `agentdeck-app-press`, with no resend. A press listens once (`v.once`), so after
  // the message 🎤's own mode decides what comes next. While it listens, a press ends
  // the message without changing 🎤's mode (`pressFinish`). In a voice conversation a
  // press always opens the listening (`AgentDeckVoiceTalk.press`, #6103). While the microphone is
  // open, the earbuds' double press arrives as a short drop of their call link, which
  // the app turns into the same press; the press records below show which it was.
  var pressTold = false;
  function tellPresses() {
    if (!app.inApp) return;
    var want = !!voice || conversing();
    if (want === pressTold) return;
    pressTold = want;
    console.log('agentdeck-app-presses:' + (want ? 1 : 0));
  }
  document.addEventListener('agentdeck:voice-state', tellPresses);  // a conversation too
  // "Send press log" asks the app for its records now; it answers at once, under the
  // chat on screen. Records otherwise come with the next press (#5122: the owner chose
  // no collection of its own on each voice-mode change).
  function askPressLog() {
    if (app.inApp) console.log('agentdeck-app-press-log');
  }
  // Press records to the deck's voice log; best effort, never retried.
  // The app hands each record over once, so a page with voice mode never on logs them
  // under its own chat.
  function logPresses(rows, key) {
    if (!key || !rows.length) return;
    try {
      fetch('/api/voice/sent', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
        body: JSON.stringify({ session_key: key, id: phraseId(Date.now()), press: rows })
      }).catch(function () { /* only logged */ });
    } catch (e) { /* only logged */ }
  }
  function appRows(list) {
    return (Array.isArray(list) ? list : []).map(function (r) {
      return { source: 'app', n: r.n, at: r.at, what: r.what, audio: r.audio, route: r.route };
    });
  }
  document.addEventListener('agentdeck-app-press-log', function (event) {
    var d = event.detail || {};
    // `now` comes with every collection, so a log with no key in it is still a log.
    logPresses(appRows(d.log).concat(appRows(d.now ? [d.now] : [])), sessionKey());
  });
  // What a press does, by state; the answer is logged with the press's number.
  function pressAct(v, call) {
    if (conversing()) return conversation.press(call);
    if (!v) return 'ignored: voice mode off';
    // A call-link drop is a press only on the page's own open microphone: with it
    // closed, the drop is another call's (#5003 review).
    if (call && !v.captureReady) return 'ignored: call link with the microphone closed';
    if (v.relaying || v.doneTap) return 'ignored: a message is being sent';
    if (!appAllowsVoice()) return 'ignored: voice paused in the background';
    var was = paused(v) ? 'paused' : v.mode;
    v.pressed = true;
    // A pause (a listener that stalled or would not start) ends, and the press still
    // listens for its one message, rather than going on as a tap on 🎧 would.
    if (paused(v)) endPause(v);
    if (v.mode === 'listening') { pressFinish(v); return 'finished the message'; }
    if (v.mode === 'speaking') stopSpeaking(v);
    v.once = 'AirPods press';
    if (!v.captureReady) openMicrophone(v);
    listen(v.question ? 'question' : working() ? 'turn' : 'answer');
    // What really happened: dictation running, or a deck-chat jump due, take the
    // press as a 🎤 tap would, and the log says so rather than "listening".
    if (voice !== v) return 'did not listen: voice mode left this page (was ' + (was || 'idle') + ')';
    var now = paused(v) ? 'paused' : v.mode;
    return (now === 'listening' ? 'listening' : 'did not listen, now ' + (now || 'idle')) +
      ' (was ' + (was || 'idle') + ')';
  }
  document.addEventListener('agentdeck-app-press', function (event) {
    var d = event.detail || {};
    var v = current();
    var key = (v && v.key) || sessionKey();
    var did = pressAct(v, d.call === true);
    console.log('agentdeck-app-press:' + did);
    logPresses(appRows(d.log).concat([{ source: 'page', n: d.n, at: Date.now(), what: did }]), key);
  });
  // When someone last touched this page or came back to it (#4645).
  var touchedAt = 0;
  var AT_HAND_MS = 30000;
  function touched(event) {
    if (!event.isTrusted) return;
    touchedAt = Date.now();
  }
  document.addEventListener('pointerdown', touched, true);
  document.addEventListener('keydown', touched, true);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) touchedAt = Date.now();
  });
  // Whether voice mode went on by itself after a reload in this browser, with no touch:
  // '1' or '0', as last seen.
  var SURVIVES_KEY = 'agentdeck:voice-survives-reload';
  function survives(yes) {
    if (touchedAt) return;
    try { localStorage.setItem(SURVIVES_KEY, yes ? '1' : '0'); } catch (e) { /* not stored */ }
  }
  function survivesReload() {
    try { return localStorage.getItem(SURVIVES_KEY) === '1'; } catch (e) { return false; }
  }
  // The audio of a chat just left in place, playing already, for the next one.
  var spare = null;

  function sessionKey() {
    var transcript = document.querySelector('.transcript[data-session-key]');
    return transcript ? transcript.getAttribute('data-session-key') : '';
  }

  // Which chat voice mode talks to (#4349): the box's Main / Side switch decides. On
  // Side chat, words go to the side chat and only its replies are read; the main
  // chat's are left unheard. The fast agent stays the main chat's: one voice
  // conversation, whichever chat it goes to.
  function onSide(v) { return !!v && v.target === 'side'; }

  function switchShown() {
    var panel = window.agentdeckSidePanel;
    return panel && typeof panel.mode === 'function' && panel.mode() === 'side' ? 'side' : 'main';
  }

  function sideKey() {
    var body = document.querySelector('[data-side-view] [data-side-view-body]');
    return (body && body.getAttribute('data-side-session-key')) || '';
  }

  function current() {
    if (!voice) return null;
    if (!voice.form.isConnected || sessionKey() !== voice.key) {
      off('', true);
      return null;
    }
    return voice;
  }

  // ---- status bubble and button ------------------------------------------

  function showStatus(text) {
    var status = voice && voice.status;
    if (!status) return;
    setStatus(status, text);
  }

  // The bubble hangs from 🎧's right edge. On a crowded phone composer there is
  // less room to its left than the text needs, so it slides right until it is
  // back on the screen, rather than running off the left edge (#3497). Its CSS
  // max-width (70vw) keeps it narrower than the screen.
  var STATUS_MARGIN = 8;

  function setStatus(status, text) {
    status.textContent = text;
    status.hidden = !text;
    status.style.right = '';
    if (!text) return;
    var left = status.getBoundingClientRect().left;
    if (left < STATUS_MARGIN) status.style.right = (left - STATUS_MARGIN) + 'px';
  }

  function setMode(mode) {
    if (voice.mode !== mode && (voice.mode === 'waiting' || mode === 'waiting')) {
      logWaiting(voice, mode === 'waiting');
    }
    voice.mode = mode;
    voice.button.setAttribute('data-voice-state', mode);
    showMic(voice);
    announce(mode);
  }

  // 🎤 shows whether voice mode listens through it: `data-voice-hears` while it is
  // switched on, `data-voice-state` while a listener runs. Its `aria-pressed` stays
  // dictation's own, which `dictating()` reads.
  function showMic(v) {
    tellPresses();
    if (!v.mic) return;
    // A tap that stopped it with 🎧 off shows 🎤 off at once, while its words go (#4201).
    var on = v.hears || (listeningMode(v) && !v.doneTap);
    if (on) v.mic.setAttribute('data-voice-hears', '');
    else v.mic.removeAttribute('data-voice-hears');
    if (on && listeningMode(v)) v.mic.setAttribute('data-voice-state', v.mode);
    else v.mic.removeAttribute('data-voice-state');
    v.mic.title = !on ? (v.reads ? MIC_TITLE.off : MIC_TITLE.plain) : v.mode === 'waiting' ? wakeName(MIC_TITLE.waiting) : MIC_TITLE.listening;
  }

  // `&made=`: when the page sends a voice request, so the deck logs one long on its
  // way (#4981). Not a phrase's id: that is named when its recording starts, so a
  // long phrase would look late.
  function madeQuery() {
    return '&made=' + Date.now().toString(36);
  }

  // A name for a waiting phrase or a spell of waiting in the wake log (#3476).
  function wakeLogId() {
    return Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
  }

  // When a spell of waiting starts and stops, for the wake log, so the report counts
  // the time really spent waiting (#3476); best effort, and only where the detector
  // is asked.
  function logWaiting(v, start) {
    if (v.wake === 'whisper') return;
    if (start) v.spell = wakeLogId();
    if (!v.spell) return;
    var body = JSON.stringify({ waiting: start ? 'start' : 'stop', spell: v.spell });
    if (!start) v.spell = null;
    try {
      fetch('/api/speech/wake-log', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
        body: body
      }).catch(function () { /* only logged */ });
    } catch (e) { /* only logged */ }
  }

  // A page closed while waiting ends the spell too.
  window.addEventListener('pagehide', function () {
    if (voice && voice.mode === 'waiting') logWaiting(voice, false);
  });

  // Every change of state is told to the page. base.html keeps
  // the live stream open with the page hidden while `html.voice-on` is set, or no
  // reply would reach it, and closes it on 'off' (#3408).
  function announce(mode) {
    document.documentElement.classList.toggle('voice-on', mode !== 'off');
    document.dispatchEvent(new CustomEvent('agentdeck:voice-state', { detail: { mode: mode } }));
    keepAwake();
  }

  // Inside the Android app, the WebView freezes a page hidden for about five
  // minutes, microphone or not, and a frozen page runs nothing: "Hey Jarvis" goes
  // unheard until the app is opened again (#4958; measured on a Chromium 130
  // WebView). A page playing sound is not frozen, so while voice mode may go on
  // hidden (in the app, with headphones) it plays a 30 Hz tone too quiet to hear
  // (-54 dBFS), and stops it once the page shows again, headphones go, voice mode
  // ends, or it rests for a tap because this browser refused to listen or read
  // hidden (nothing goes on by itself then). A suspended sound plays nothing, so
  // it is resumed for the tone; one the browser stops meanwhile goes through the
  // retry of #4904, which comes back here.
  var AWAKE_HZ = 30;
  var AWAKE_GAIN = 0.002;
  var awake = null;
  function keepAwake() {
    var v = voice;
    var forTap = !!v && v.mode === 'resting' && !v.appRetrying &&
      !!(v.blocked && (v.blocked.listen || v.blocked.speak));
    var want = !!v && appHeadphones() && document.hidden && !forTap && !!v.audio &&
      v.audio.state !== 'closed' && !!v.audio.createOscillator;
    if (awake && (!want || awake.audio !== v.audio)) {
      try { awake.tone.stop(); awake.tone.disconnect(); awake.gain.disconnect(); } catch (e) { /* gone */ }
      awake = null;
    }
    if (!want) return;
    if (v.audio.state === 'suspended' && v.audio.resume) {
      try { v.audio.resume().then(null, function () { /* tried again on its next change */ }); } catch (e) { /* tried again */ }
    }
    if (awake) return;
    try {
      var tone = v.audio.createOscillator();
      var gain = v.audio.createGain();
      tone.frequency.value = AWAKE_HZ;
      gain.gain.value = AWAKE_GAIN;
      tone.connect(gain);
      gain.connect(v.audio.destination);
      tone.start();
      awake = { audio: v.audio, tone: tone, gain: gain };
    } catch (e) { /* no sound to keep it awake: a freeze still says so on waking */ }
  }

  // Whether a waiting phrase is being checked for the wake word (the detector's
  // `/api/speech/wake?id=…`, or Whisper where it decides), told to the page as
  // `agentdeck:voice-check`: the kiosk tells its embedding page so (#4388). It ends
  // when the phrase's listener does, woken or not.
  function checking(rec, on) {
    if (!!rec.checking === on) return;
    rec.checking = on;
    var v = rec.v;
    v.checks = Math.max(0, (v.checks || 0) + (on ? 1 : -1));
    document.dispatchEvent(new CustomEvent('agentdeck:voice-check', {
      detail: { checking: v.checks > 0 }
    }));
  }

  // ---- tones --------------------------------------------------------------

  // How loud voice mode's beeps peak: 0.15 was too quiet to hear across a kitchen,
  // so the owner asked for louder ones everywhere (#4364).
  var BEEP_GAIN = 0.6;
  var LAST_BEEP_MS = 400;
  function tone(freq) {
    var v = voice;
    var ctx = v && v.audio;
    if (!ctx) return;
    try {
      var osc = ctx.createOscillator();
      var gain = ctx.createGain();
      osc.frequency.value = freq;
      gain.gain.setValueAtTime(0.0001, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(BEEP_GAIN, ctx.currentTime + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + 0.18);
      osc.connect(gain).connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.2);
    } catch (e) { /* no audio here */ }
  }

  // A beep that says whether it listens, and its row in the voice log (#5628): where the
  // owner hears none, the row says whether one was played and into which headset.
  function soundMic(v, freq, what) {
    tone(freq);
    if (freq === 330) v.endTold = true;
    logPresses([{ source: 'mic', at: Date.now(), what: freq + ' Hz · ' + what,
      audio: 'sound ' + (v.audio ? v.audio.state : 'off'),
      route: v.capture && v.capture.headset ? 'headset in call mode' : 'no headset' }], v.key);
  }

  // ---- what to speak ------------------------------------------------------

  // Block-level pieces of a message as plain text. The markdown pass renders a
  // paragraph break as two <br>s and code, lists and tables as their own
  // elements; before it runs the text is raw markdown. Both read the same way.
  var BLOCK = /^(P|PRE|UL|OL|TABLE|BLOCKQUOTE|H[1-6]|DIV|HR|DETAILS)$/;

  // Inline code is for the screen: a node's text without its <code> spans.
  function proseText(node) {
    if (node.tagName === 'CODE') return '';
    var copy = node.cloneNode(true);
    copy.querySelectorAll('code').forEach(function (code) { code.remove(); });
    return copy.textContent;
  }

  function blocks(textEl) {
    var parts = [];
    var inline = '';
    function flush() {
      inline.split(/\n\s*\n/).forEach(function (chunk) {
        var text = chunk.trim();
        if (!text) return;
        var prose = !/^(```|~~~|\||#|[-*+] |\d+\. |>)/.test(text) && text.indexOf('```') < 0;
        parts.push({ prose: prose, text: text });
      });
      inline = '';
    }
    textEl.childNodes.forEach(function (node) {
      if (node.nodeType === 3) { inline += node.nodeValue; return; }
      if (node.nodeType !== 1) return;
      if (node.tagName === 'BR') { inline += '\n'; return; }
      if (BLOCK.test(node.tagName)) {
        flush();
        var prose = node.tagName === 'P';
        var text = (prose ? proseText(node) : node.textContent).trim();
        if (text) parts.push({ prose: prose, text: text });
        return;
      }
      inline += proseText(node);
    });
    flush();
    return parts;
  }

  // Raw markdown's code spans, URLs and file paths, absolute or relative
  // ("/var/app.py", "src/app.py", "foo/bar"), are not read; "and/or" is a word.
  var PATH = /(^|\s)[\w.~-]*(?:\/[\w.-]+)+\/?(?=[\s,;:!?)]|$)/g;

  function speakable(text) {
    return text
      .replace(/`[^`\n]*`/g, '')
      .replace(/https?:\/\/\S+/g, '')
      .replace(PATH, function (match, lead) { return /^\s?and\/or$/i.test(match) ? match : lead; })
      .replace(/[`*_#>|]/g, '')
      .replace(/\s+/g, ' ')
      .trim();
  }

  // Short words only one of the two languages uses, as whole words.
  var FI_WORDS = /^(ja|ei|se|ne|että|kun|mitä|mikä|miten|missä|onko|olen|olet|ole|tämä|tuo|nyt|myös|mutta|vain|jo|vielä|kyllä|joo|en|et|hän|minä|sinä|voi|voit|sitten|jos|niin|tai|siitä|sen|kaikki|tee|katso|kerro|valmis|selvä)$/;
  var EN_WORDS = /^(the|a|an|and|is|are|was|were|be|been|what|which|who|how|why|where|when|has|have|had|do|does|did|of|to|in|it|its|this|that|these|those|with|for|you|your|i|we|they|she|not|yes|can|will|would|should|could|there|here|from|about|please|done|ready|okay|ok|all|any|some|my|our|one|two|now|no|so|up|out|just|new|see|need)$/;
  // The shape of a word the lists do not hold. Finnish: its own letters, long
  // vowels, an "h" next to a consonant ("virhe", "tehty"), case and verb endings.
  // English: "th", "sh", "ck" and the like, letters Finnish words lack, its own
  // endings, and a final consonant Finnish words do not end in.
  var FI_SHAPE = /[åäö]|aa|ii|uu|yy|[bdfjklmnrv]h|h[bdfgjklmnprstv]|(ssa|sta|lla|lta|lle|ksi|nen|tiin|aan|iin|sti|ttu|tty|tu|ty|ut|yt|vat|mme|tte)$/;
  var EN_SHAPE = /th|sh|ch|wh|ph|gh|ck|ee|oo|ea|ou|[cqwxzfb]|(ing|ed|ly|tion|ness|ment|ful|ous)$|[bcdfghjkmpqvwxz]$/;

  // A phrase under this many seconds of speech is a fragment (#3934).
  var FRAGMENT_S = 1.0;
  // A fragment of only these is meant: an answer (voice_helper.ANSWER_WORDS and the
  // "juu" Whisper mishears), a command, a number.
  var MEANT_SHORT = ('juu joo jep jees kyllä ei en yes yeah yep yup no nope you jo yo ' +
    'stop cancel ok okay').split(' ').concat(Object.keys(NUMBER_WORDS));

  // Whether a message's words are a fragment of noise (#3934): under FRAGMENT_S of
  // speech, Finnish pinned, not an answer or command, English by their words and
  // holding one of English's own small words. Whisper made "Peace on you." and
  // "Korea Any." of breaths and clicks; the owner speaks Finnish, so a whole short
  // phrase in English is noise. A word's shape alone is not enough: "Ootko?",
  // "Oota!" and "Back." look English by it (#3934 review), and doubt alone is not
  // either: "Odota." reads as neither language.
  function fragment(v, text, heard) {
    if (v.always !== 'fi' || (v.purpose !== 'answer' && v.purpose !== 'turn')) return false;
    if (typeof heard.speech_s !== 'number' || heard.speech_s >= FRAGMENT_S) return false;
    var said = words(text);
    if (said.every(function (word) { return MEANT_SHORT.indexOf(word) >= 0; })) return false;
    var small = said.some(function (word) { return EN_WORDS.test(word); });
    return small && wordsLanguage(text) === 'en';
  }

  // 'fi' or 'en' for what `text` is written in, '' when its words do not tell.
  function wordsLanguage(text) {
    var fi = 0;
    var en = 0;
    (text || '').toLowerCase().split(/[^a-zåäö']+/).forEach(function (word) {
      if (!word) return;
      if (FI_WORDS.test(word)) { fi++; return; }
      if (EN_WORDS.test(word)) { en++; return; }
      var finnish = FI_SHAPE.test(word);
      var english = EN_SHAPE.test(word);
      if (finnish && !english) fi++;
      else if (english && !finnish) en++;
    });
    if (fi === en) return '';
    return fi > en ? 'fi' : 'en';
  }

  // Whether `text` is English beyond doubt: no Finnish letter or Finnish small word,
  // and at least three English small words (#3875). Strict, so a Finnish reply full
  // of English tech words still reads as Finnish for an owner who speaks only that.
  function clearlyEnglish(text) {
    var en = 0;
    var words = (text || '').toLowerCase().split(/[^a-zåäö']+/);
    for (var i = 0; i < words.length; i++) {
      if (/[åäö]/.test(words[i]) || FI_WORDS.test(words[i])) return false;
      if (EN_WORDS.test(words[i])) en++;
    }
    return en >= 3;
  }

  function cut(text) {
    if (text.length <= SPOKEN_MAX_CHARS) return text;
    var clipped = text.slice(0, SPOKEN_MAX_CHARS);
    var stop = Math.max(clipped.lastIndexOf('. '), clipped.lastIndexOf('? '),
      clipped.lastIndexOf('! '));
    if (stop > SPOKEN_MAX_CHARS / 3) return clipped.slice(0, stop + 1);
    return clipped.slice(0, clipped.lastIndexOf(' ')) + '…';
  }

  // A message that opens with a "🔊" paragraph: its words, else ''.
  function markedOpening(textEl) {
    var first = blocks(textEl)[0];
    if (!first || !first.prose || first.text.indexOf(MARK) !== 0) return '';
    return speakable(first.text.slice(MARK.length));
  }

  // The words of the message's "🔊" paragraph, or null when it has none.
  function markedPart(textEl) {
    var parts = blocks(textEl);
    for (var i = 0; i < parts.length; i++) {
      // Only a prose paragraph: a 🔊 inside a code block is still code.
      if (parts[i].prose && parts[i].text.indexOf(MARK) === 0) {
        return speakable(parts[i].text.slice(MARK.length));
      }
    }
    return null;
  }

  // The "🔊" paragraph if the agent wrote one; else the first prose paragraph.
  function spokenPart(textEl) {
    var marked = markedPart(textEl);
    if (marked !== null) return marked;
    var parts = blocks(textEl);
    for (var j = 0; j < parts.length; j++) {
      if (!parts[j].prose) continue;
      var text = speakable(parts[j].text);
      if (!text) continue;
      var clipped = cut(text);
      var more = parts.length > 1 || clipped !== text;
      // Said in the voice that reads the words before it (#3875).
      var v = current();
      var said = SAID[v ? spokenLanguage(v, clipped) : 'en'];
      return clipped + (more ? ' ' + said.more : '');
    }
    return parts.length ? ownLine('reply') : '';
  }

  function lastReply() {
    var replies = document.querySelectorAll(
      (onSide(voice) ? '[data-side-view-log]' : '.transcript') +
      ' .ev.assistant:not(.sub):not(.failed)');
    var last = replies[replies.length - 1];
    return last && last.querySelector('.ev-text') ? last : null;
  }

  // ---- speaking -----------------------------------------------------------

  // One of voice mode's own lines (`SAID`), in the language the owner speaks.
  function ownLine(key) {
    var v = current();
    return wakeName(SAID[(v && v.always) || 'en'][key]);
  }

  // `lang` is 'en' or 'fi'; unset, the owner's own language. `open`: more sentences
  // follow as the agent writes them (`moreDraft`). Returns the reading's token.
  function speak(text, then, lang, open) {
    var v = current();
    if (!v) return;
    // The phrases this reading is the answer of (`replyRead`), and only this one's.
    var clocks = v.readClocks || [];
    v.readClocks = null;
    // 🎧 off (#3540): voice mode's own lines go unsaid, and what follows them runs.
    if (!v.reads) {
      stopListening(v);
      if (then) then();
      return;
    }
    if (document.hidden && v.blocked.speak && !appHeadphones()) { background(v, 'speak'); return; }
    if (!appAllowsVoice()) { background(v, 'headphones'); return; }
    stopListening(v);
    clearTimeout(v.speechWatch);
    clearTimeout(v.quietTimer);
    silence(v);
    v.noting = false;
    v.voicedAt = Date.now();
    var token = { clocks: clocks, open: !!open };
    // A reading's sound begins: replies landing from now are heard in turn (#5232).
    if (v.reading && !v.speaking) {
      var shown = lastReply();
      v.readFrom = shown ? shown.id : '';
    }
    v.speaking = token;
    setMode('speaking');
    showStatus('Speaking…');
    hostSpeak(v, text, lang || v.always || 'en', token, then);
    return token;
  }

  function spoke(token, then) {
    if (!voice || voice.speaking !== token) return;
    var v = voice;
    v.speaking = null;
    v.source = null;
    v.voicedAt = Date.now();
    if (then) then();
    if (voice === v && !v.speaking) watchQuiet(v);
  }

  // A request to the host's speech service. A 503 or a dropped connection is most
  // likely the service restarting after a crash, so the same request is sent again
  // a few times, saying so, before the caller is told it failed (#3424). `back`
  // puts the status back once a retried request gets through.
  function hostRequest(v, url, init, live, back, retries) {
    var tries = 0;
    var most = retries === undefined ? HOST_RETRY_MS.length : retries;
    function attempt() {
      var stop = window.AbortController ? new AbortController() : null;
      var timer = stop && setTimeout(function () { stop.abort(); }, HOST_ANSWER_MS);
      var sent = stop ? Object.assign({}, init, { signal: stop.signal }) : init;
      return fetch(url, sent).then(function (response) {
        clearTimeout(timer);
        if (response.status >= 500) throw new Error('speech ' + response.status);
        if (!response.ok) {
          var refused = new Error('speech ' + response.status);
          refused.final = true;
          throw refused;
        }
        if (tries && voice === v && live()) back();
        return response;
      }).catch(function (error) {
        clearTimeout(timer);
        if (error.final || tries >= most || !live()) throw error;
        var wait = HOST_RETRY_MS[tries++];
        var unanswered = stop && stop.signal.aborted;
        if (voice === v) {
          showStatus(unanswered ? 'No answer from the deck · trying again…'
            : 'Speech service restarting · trying again…');
        }
        // A hidden tab's speech watch counts from after the wait: this silence is ours.
        if (voice === v && v.speaking) v.progressAt = Date.now() + wait;
        return new Promise(function (resolve) { setTimeout(resolve, wait); }).then(function () {
          if (!live()) throw error;
          return attempt();
        });
      });
    }
    return attempt();
  }

  // A sentence ends at . ! ? or … with a capital, a digit or a quote after the
  // space, so "e.g. the" stays whole; a piece of under three letters ("1.") joins
  // the next one.
  var SENTENCE_END = /([.!?…]+["'”’)\]]*)\s+(?=["'“‘(]?[\p{Lu}\p{N}])/u;

  function sentences(text) {
    var pieces = [];
    var rest = text.trim();
    var carry = '';
    while (rest) {
      var found = SENTENCE_END.exec(rest);
      var piece = found ? rest.slice(0, found.index + found[1].length) : rest;
      rest = found ? rest.slice(found.index + found[0].length) : '';
      piece = carry + piece;
      carry = '';
      if (rest && piece.replace(/[^\p{L}]/gu, '').length < 3) { carry = piece + ' '; continue; }
      pieces.push(piece);
    }
    return pieces;
  }

  // The host's voice, played through the AudioContext the 🎧 tap opened, so iOS
  // lets it play later without a tap of its own. It is asked for one sentence at a
  // time (#3480): the first plays as soon as it is ready, and the rest are made in
  // turn while it plays, so the wait before speech does not grow with the text.
  // An open reading (`token.open`, #4543) takes more sentences while it plays
  // (`played.more`), and at the end of what it has waits for them until closed.
  function hostSpeak(v, text, lang, token, then) {
    var parts = sentences(text);
    var played = { text: text, parts: parts.length ? parts : [text], buffers: [], index: 0,
      token: token, then: then, open: !!token.open, requested: 0, fetching: false };
    token.played = played;
    v.lastReading = { text: text, at: Date.now() };
    // Hidden, the watch below pauses it if the audio never starts or stops moving.
    progressed(v, played.parts[0].length);
    watchSpeech(v);
    function live() { return voice === v && v.speaking === token; }
    function failed() {
      if (live()) off(UNREACHABLE);
    }
    function fetchPart(i) {
      played.requested = i + 1;
      played.fetching = true;
      hostRequest(v, '/api/speech/say', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: played.parts[i], language: lang })
      }, live, function () {
        showStatus('Speaking…');
      }).then(function (response) {
        return response.arrayBuffer();
      }).then(function (data) {
        if (!live()) return;
        v.audio.decodeAudioData(data, function (buffer) {
          if (!live()) return;
          played.buffers[i] = buffer;
          played.fetching = false;
          if (i + 1 < played.parts.length) fetchPart(i + 1);
          if (!i) {
            play(v, played, 0);
            overhear(v, v.played);
          } else if (v.played === played && played.waiting && played.index === i) {
            // The sentence before ended first: this one goes on from there.
            played.waiting = false;
            play(v, played, 0);
          }
        }, failed);
      }).catch(failed);
    }
    played.more = function (more, close) {
      if (!live()) return;
      if (more.length) {
        played.parts = played.parts.concat(more);
        played.text += ' ' + more.join(' ');
        v.lastReading = { text: played.text, at: Date.now() };
        if (!played.fetching && played.requested < played.parts.length) {
          fetchPart(played.requested);
        }
      }
      if (close) played.open = false;
      // It had read all it had: what came next plays when made, or the reading ends.
      if (close && played.waiting && played.index >= played.parts.length) {
        finishPlayed(v, played);
      }
    };
    fetchPart(0);
  }

  // The last sentence of a reading ended.
  function finishPlayed(v, played) {
    var overheard = v.overheard;
    v.played = null;
    v.overheard = null;
    if (overheard) overheard.abort();
    spoke(played.token, played.then);
  }

  // Plays the current sentence of the host's voice from `offset` seconds in,
  // remembering where it started so a pause knows where to come back to. Its end
  // plays the next sentence, or waits for it to be made; the last one's end is the
  // reading's.
  function play(v, played, offset) {
    var source = v.audio.createBufferSource();
    source.buffer = played.buffers[played.index];
    source.connect(v.audio.destination);
    source.onended = function () {
      if (v.source !== source) return;
      if (played.index + 1 < played.parts.length) {
        played.index++;
        v.source = null;
        if (played.buffers[played.index]) {
          play(v, played, 0);
        } else {
          played.waiting = true;
          progressed(v, played.parts[played.index].length);
        }
        return;
      }
      if (played.open) {
        // The agent has not written the next sentence yet: it plays once it is made.
        played.index++;
        v.source = null;
        played.waiting = true;
        progressed(v, 0);
        return;
      }
      finishPlayed(v, played);
    };
    played.from = v.audio.currentTime - offset;
    v.played = played;
    v.source = source;
    source.start(0, offset);
    if (!played.index && !offset) heardVoice(v, played.token);
  }

  // ---- talking over the host's voice (#3426) -------------------------------

  // Over a reading in Jarvis mode the room's level is the reading's own, so a phrase
  // cut at a pause rarely holds "Hey Jarvis" whole: on the owner's phone the
  // detector got scraps of a second while it heard the whole name in the same sound
  // (#3842). So it is also given the last WINDOW_MS of sound every WINDOW_EVERY_MS,
  // one at a time, kept on the reading across listeners. A window that wakes
  // silences the reading at once, and what is said next is the message, as after a
  // woken phrase; nothing pauses on any other sound.
  var WINDOW_MS = 1600;
  var WINDOW_EVERY_MS = 400;
  // Woken by a window with no words after it, the name was said alone.
  var WOKEN_WAIT_MS = 1500;

  function watchWindow(v, played, samples, rate) {
    var win = played.window || (played.window = { chunks: [], since: 0, pending: false });
    if (!v.source || v.played !== played) return;
    var chunkMs = samples.length * 1000 / rate;
    win.chunks.push(samples);
    while ((win.chunks.length - 1) * chunkMs >= WINDOW_MS) win.chunks.shift();
    win.since += chunkMs;
    if (win.pending || win.since < WINDOW_EVERY_MS || win.chunks.length * chunkMs < WINDOW_MS) return;
    win.since = 0;
    win.pending = true;
    var clip = wav(win.chunks, rate);
    fetch('/api/speech/wake?window=1' + madeQuery() + wakeQuery() + langQuery(v) + micQuery(clip), {
      method: 'POST', headers: { 'Content-Type': 'audio/wav' }, body: clip
    }).then(function (response) {
      return response.json();
    }).then(function (found) {
      win.pending = false;
      if (quietNight()) return;
      var rec = v.overheard;
      if (!found.woken || !rec || rec.woken || rec.waking !== 'detector' || !v.source) return;
      if (voice !== v || v.played !== played) return;
      rec.woken = true;
      rec.wokeAt = rec.waited || 0;
      var source = v.source;
      v.source = null;
      played.held = true;
      played.at = Math.max(0, v.audio.currentTime - played.from);
      try { source.stop(); } catch (e) { /* already ended */ }
      progressed(v, 0);
      showStatus('Listening…');
    }, function () { win.pending = false; });
  }

  // While it reads with 🎤 on, the microphone stays open, so "Hey Jarvis" can stop
  // it, in After replies too (#5628). Since #3842 no echo cancelling is
  // asked for (it put the phone in call mode, too quiet to hear), so the reading's own
  // sound reaches the microphone, and the checks below let that echo go. The room's
  // talk would cut every reply short (#3540): each phrase goes to the wake word
  // detector, and only "Hey Jarvis" stops the reading (#3798), the words after it
  // being the message; a pause that was only the echo resumes a second before it. A reading that says the name itself is heard by Whisper, so its own
  // echo (which the detector wakes on) is let go of.
  var REWIND_S = 1;

  function overhear(v, played, woken) {
    if (!v.hears || !v.capture || v.played !== played) return;
    var rec = new HostRecognition(v);
    rec.unasked = true;
    v.overheard = rec;
    rec.waking = wakeWord().re.test(played.text) ? 'whisper' : v.wake;
    if (woken) { rec.woken = true; rec.wokeAt = 0; }
    if (rec.waking === 'detector') rec.onchunk = function (samples, rate) {
      watchWindow(v, played, samples, rate);
    };
    var lang = [v.lang, v.heardLang];
    rec.onresult = function (event) {
      var text = event.results[0][0].transcript;
      v.misheard = false;
      if (v.overheard !== rec) { logDropped(v, text, 'heard after the reading ended'); return; }
      var name = findName(text, rec.woken || event.results[0].woke);
      // Woken by a window, a phrase that is only the reading's echo was the name
      // alone (#3842).
      if (rec.woken && !name && echoOf(text, played.text)) {
        text = wakeWord().name;
        name = wakeWord().re.exec(text);
      } else if (rec.woken && !name) {
        // The woken listener's words are the message ("Deploy it."), but Whisper may
        // have written the name the detector heard some other way (#4825 review): a
        // call spelt close to it goes, and when it was all ("Harvest.") it was the
        // name alone, so it listens for the message rather than send the call.
        var misspelt = misspeltCall(text, event.results[0].doubts);
        if (misspelt && misspelt.text) {
          text = misspelt.text;
          event.results[0].doubts = misspelt.doubts;
        } else if (misspelt) {
          logDropped(v, text, 'the name alone, misheard');
          text = wakeWord().name;
          event.results[0].doubts = [];
          name = wakeWord().re.exec(text);
        }
      }
      if (!rec.woken && ((!name && !event.results[0].woke) || echoOf(text, played.text))) {
        logDropped(v, text, echoOf(text, played.text) ? 'the reading heard back'
          : 'said over the reading without the name');
        // What the host made of the reading is not what the person speaks.
        v.lang = lang[0];
        v.heardLang = lang[1];
        return;
      }
      v.overheard = null;
      v.played = null;
      // Words too short to be checked ("stop") did not pause it.
      var source = v.source;
      v.source = null;
      if (source) { try { source.stop(); } catch (e) { /* already ended */ } }
      // Woken, the words after the name are the message, and with none it beeps and
      // listens for one (#3781); "Hey Jarvis, stop" only stops it.
      var doubts = event.results[0].doubts || [];
      if (name) {
        var after = afterWake(text, doubts, name);
        text = after.text;
        doubts = after.doubts;
      }
      var stop = words(text).join(' ') === 'stop';
      if (!stop) v.once = 'talked over the reading';
      // Its end listens, and that listening starts from these words.
      if (!stop) {
        v.interrupted = text;
        v.interruptedDoubts = doubts;
        // Timed as any phrase heard (#4360), the speech model's part with it.
        v.interruptedClock = { end: rec.endedAt || Date.now(), words: Date.now(),
          stt: event.results[0].stt, early: event.results[0].early };
      }
      var reading = v.reading;
      spoke(played.token, played.then);
      v.interrupted = '';
      v.once = false;
      cutShort(v, reading, played);
    };
    // A stalled microphone or a failed host: the rest of this reading is not heard.
    rec.onerror = function () { if (v.overheard === rec) played.deaf = true; };
    rec.onend = function () {
      if (v.overheard !== rec) return;
      v.overheard = null;
      if (voice !== v || v.played !== played || v.speaking !== played.token) return;
      // Woken by a window, the reading stays silent and the next listener takes
      // what is said after the name (#3842).
      if (played.held && !rec.woken) {
        played.held = false;
        play(v, played, Math.max(0, played.at - REWIND_S));
        showStatus('Speaking…');
      }
      if (!played.deaf) overhear(v, played, rec.woken);
    };
    try { rec.start(); } catch (e) { v.overheard = null; }
  }

  // Nothing, or two or more words the reading says in that order with nothing
  // between: what the microphone heard was not the person. Shared words are not
  // enough, or "the branch is not merged" over "the branch is merged" is lost.
  function echoOf(text, reading) {
    var said = words(text);
    if (!said.length) return true;
    var read = words(reading);
    // One word is the person's ("stop", "yes"), unless it is the whole reading: with
    // no echo cancelling, a one-word reply reaches the microphone itself (#3842).
    if (said.length < 2) return read.length === 1 && read[0] === said[0];
    return (' ' + read.join(' ') + ' ').indexOf(' ' + said.join(' ') + ' ') >= 0;
  }

  // A long phrase that is mostly the last reading, word for word in its order: the
  // reading heard back, with the few words Whisper wrote another way (#4368: "Netin
  // tuokset …" for "Netin tulokset …"). Short phrases stay the person's, so "the
  // branch is not merged" over "the branch is merged" still goes.
  var ECHO_MIN_WORDS = 6;
  var ECHO_SHARE = 0.8;
  var ECHO_RECENT_MS = 60 * 1000;
  function echoOfReading(v, text) {
    var last = v.lastReading;
    if (!last || Date.now() - last.at > ECHO_RECENT_MS + last.text.length * STALL_MS_PER_CHAR) return false;
    var said = words(text);
    if (said.length < ECHO_MIN_WORDS) return false;
    var read = words(last.text);
    // The longest run of the phrase's words found in the reading in the same order.
    var row = new Array(read.length + 1).fill(0);
    for (var i = 0; i < said.length; i++) {
      var prev = 0;
      for (var j = 1; j <= read.length; j++) {
        var keep = row[j];
        row[j] = said[i] === read[j - 1] ? prev + 1 : Math.max(row[j], row[j - 1]);
        prev = keep;
      }
    }
    return row[read.length] >= ECHO_SHARE * said.length;
  }

  function progressed(v, chars) {
    v.sentenceChars = chars;
    v.progressAt = Date.now();
    v.stallMs = HIDDEN_SPEAK_STALL_MS + chars * STALL_MS_PER_CHAR;
  }

  // While hidden and speaking, a browser that suspends speech without a word
  // (before it starts, or part-way after a tab switch) pauses voice mode with the
  // reason. Started by `speak` and by the page hiding; it stops with either.
  function watchSpeech(v) {
    clearTimeout(v.speechWatch);
    if (!document.hidden || !v.speaking) return;
    var token = v.speaking;
    v.speechWatch = setTimeout(function () {
      if (voice !== v || v.speaking !== token) return;
      // The host's voice is moving while the audio clock moves.
      if (v.source && v.audio.currentTime !== v.audioAt) {
        v.audioAt = v.audio.currentTime;
        progressed(v, 0);
      }
      // Paused while what was said over it is transcribed (#3426): our own silence.
      // A stalled microphone or a failed host ends that listener, which plays on.
      if (!v.source && v.played && v.played.held && v.overheard) progressed(v, 0);
      // Waiting for the agent to write its next sentence (#4543): `draftStalled` ends it.
      if (!v.source && v.played && v.played.open && v.played.waiting) progressed(v, 0);
      if (document.hidden && Date.now() - v.progressAt > v.stallMs) background(v, 'speak');
      else watchSpeech(v);
    }, 1000);
  }

  function stopSpeaking(v) {
    clearTimeout(v.speechWatch);
    var played = v.speaking && v.speaking.played;
    v.speaking = null;
    cutShort(v, v.reading, played);
    if (v.reading) markReadEnd(v);
    v.reading = null;
    silence(v);
  }

  // A reading that ends was heard (#3520): only then is it the last line heard, so
  // no way of stopping one early can leave a line half heard as the last one.
  function heardOut(v, text, over) {
    if (v.reading) markReadEnd(v);
    v.reading = null;
    v.cutReading = false;
    v.cutHeard = null;
    v.lastAloud = text;
    v.answerUntil = v.hears && text.indexOf('?') >= 0
      ? Date.now() + Math.min(v.idleMs, AFTER_REPLY_MS) : 0;
    answerTime(v);  // its timer ends it
    owesListening(v, over);
  }

  // The agent has spoken (#5628): After replies listens once its turn has ended, at once
  // or when it does (#3456). `due` is 'now' when the turn of the line read is `over`
  // though a new one already runs: a message from the deck can start one while the reply
  // is read.
  function owesListening(v, over) {
    v.due = over ? 'now' : v.due || 'ended';
    v.noiseAgain = true;
  }

  // A reply or note stopped before its end — talked over, a tap, a hold, the page
  // hidden — was not heard (#3520): the next message says so, naming the last line
  // heard in full. Talked over, its end ran `heardOut`, which this undoes. How many of
  // its sentences played to their end is kept too (#5139), so the agent can judge how
  // much went unheard rather than repeat the whole reply.
  function cutShort(v, reading, played) {
    if (!reading) return;
    v.due = false;
    v.answerUntil = 0;
    v.cutReading = true;
    v.lastAloud = reading.last;
    v.cutHeard = null;
    // A reading still being written (#4543) counts even at one sentence: stopped
    // while it waited for the next, every sentence it had was heard.
    if (played && played.parts && (played.parts.length > 1 || played.open)) {
      var count = Math.min(played.index, played.parts.length);
      v.cutHeard = { count: count, of: played.parts.length, open: !!played.open,
        said: played.parts.slice(0, count).join(' ') };
    }
  }

  // What the unheard line names as heard (#3520): the last line heard in full, and
  // after a reading cut off part-way, how many of its sentences were heard (#5139).
  function heardText(last, cut) {
    var quoted = last ? '“' + last + '”' : 'nothing yet';
    if (!cut) return quoted;
    if (!cut.count) return quoted + ', and none of the next reading, cut off in its first sentence';
    if (cut.count >= cut.of) {
      return quoted + ', and then every sentence written so far of the next reading, ' +
        'stopped while more was still being written: “' + cut.said + '”';
    }
    // A reading still being written may have more sentences than it had then.
    return quoted + ', and then the first ' + cut.count + ' of the ' + cut.of +
      ' sentences' + (cut.open ? ' written so far' : '') +
      ' of the next reading, which was cut off: “' + cut.said + '”';
  }

  // Stops whatever is playing, without forgetting what was being read.
  function silence(v) {
    var source = v.source;
    var overheard = v.overheard;
    v.source = null;
    v.played = null;
    v.overheard = null;
    if (overheard) overheard.abort();
    if (source) { try { source.stop(); } catch (e) { /* already ended */ } }
  }

  // ---- listening through the host ------------------------------------------

  // The microphone, recorded the whole time voice mode is on, with 🎤's own
  // recorder (composer_speech.js, #3422). A listener takes the samples through
  // `sink`; between a phrase's cut and the next listener they wait in `carry`, so
  // words said while the last phrase is being transcribed are kept.
  var Capture = shared.Capture;
  var wav = shared.wav;
  var level = shared.level;
  var Gate = shared.Gate;

  // Which microphone heard a phrase, as its WAV carries it (#4249).
  var micQuery = shared.micQuery;

  // ---- the waiting microphone, streamed (#4539) ----------------------------

  // While it waits for the name, where the detector decides, each phrase also goes
  // to the deck as it is heard (`/api/speech/wake-stream`), so the beep comes on
  // the 80 ms frame the name ends in rather than after the 0.8 s pause. Only what the
  // level gate hears goes, with the WAKE_BEFORE_MS (1.3 s) before it, as for a clip
  // (#4824; 4 chunks where Whisper decides). The deck answers
  // each phrase once with `done` (and "Hey Jarvis" with an early `woken`, "Alexa" with
  // a `sure` that only beeps while its confirm runs, sent only where `[speech]
  // wake_sure` names it: by default "Alexa" beeps on its `woken`, #4779); a phrase
  // with no `done` 2 s after its end, or whose socket closed first, goes as a clip
  // as before, under the same id. One socket per page load (`PAGE_ID`), open while
  // the microphone is; a new one from the same page replaces the old at the deck.
  var PAGE_ID = Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 10);
  var STREAM_PING_MS = 10000;
  var STREAM_RETRY_MS = [1000, 2000, 5000, 30000];
  // After the deck said the detector cannot stream (every stream taken, none set up).
  var STREAM_REFUSED_MS = 30000;
  // How long an ended phrase waits for its `done` before it goes as a clip, unless
  // the deck said it is confirming the name with speech recognition.
  var STREAM_DONE_MS = 2000;
  // About 3.4 s of audio the socket has not sent yet (108,800 bytes): two seconds
  // behind the microphone, plus a waiting phrase's start, which goes in one burst of
  // up to WAKE_BEFORE_MS (#4824), 32 bytes a ms at 16 kHz. Past it the network is
  // stuck, and the phrase goes as a clip.
  var STREAM_BUFFERED_MAX = 64000 + 32 * (WAKE_BEFORE_MS + 100);
  // How long the stream's early beep stands for the listen after it: the longest
  // phrase (28 s) and its transcription.
  var BEEP_FRESH_MS = 40000;

  function WakeStream(v) {
    this.v = v;
    this.ready = false;
    this.closed = false;
    this.tries = 0;
    this.handlers = {};
    this.connect();
  }

  WakeStream.prototype.connect = function () {
    var self = this;
    if (self.closed || !window.WebSocket) return;
    var url = (location.protocol === 'https:' ? 'wss:' : 'ws:') + '//' + location.host +
      '/api/speech/wake-stream?page=' + PAGE_ID + wakeQuery() + langQuery(self.v);
    var ws;
    try { ws = new WebSocket(url); } catch (e) { self.retry(0); return; }
    ws.binaryType = 'arraybuffer';
    self.ws = ws;
    var refused = 0;
    ws.onopen = function () {
      if (self.ws !== ws) return;
      self.ready = true;
      self.ping = setInterval(function () { self.text({ ping: 1 }); }, STREAM_PING_MS);
    };
    ws.onmessage = function (event) {
      if (self.ws !== ws) return;
      var msg;
      try { msg = JSON.parse(event.data); } catch (e) { return; }
      if (msg.fallback) {
        // Behind or restarted tries again soon; refused waits.
        refused = /busy|no detector|refused/.test(msg.fallback) ? STREAM_REFUSED_MS : 0;
        return;
      }
      // The deck accepts before it reaches the detector: only an answer proves the
      // stream, so a detector down for long backs off to 30 s.
      self.tries = 0;
      var id = msg.done || msg.woken || msg.confirming || msg.sure;
      var handler = id && self.handlers[id];
      if (!handler) return;
      if (msg.done) { delete self.handlers[id]; handler.done(msg); }
      else if (msg.woken) handler.woken(msg);
      else if (msg.confirming) handler.confirming();
      else handler.sure();
    };
    ws.onclose = function () {
      if (self.ws !== ws) return;
      self.drop();
      self.retry(refused);
    };
  };

  // Every phrase still waiting for its answer goes as a clip.
  WakeStream.prototype.drop = function () {
    this.ready = false;
    this.ws = null;
    clearInterval(this.ping);
    var lost = this.handlers;
    this.handlers = {};
    Object.keys(lost).forEach(function (id) { lost[id].lost(); });
  };

  WakeStream.prototype.retry = function (wait) {
    var self = this;
    if (self.closed) return;
    wait = wait || STREAM_RETRY_MS[Math.min(self.tries++, STREAM_RETRY_MS.length - 1)];
    clearTimeout(self.timer);
    self.timer = setTimeout(function () { self.connect(); }, wait);
  };

  WakeStream.prototype.close = function () {
    this.closed = true;
    clearTimeout(this.timer);
    var ws = this.ws;
    this.drop();
    if (ws) try { ws.close(); } catch (e) { /* closed */ }
  };

  WakeStream.prototype.open = function () {
    return this.ready && !!this.ws && this.ws.readyState === 1 &&
      this.ws.bufferedAmount < STREAM_BUFFERED_MAX;
  };

  WakeStream.prototype.text = function (body) {
    if (!this.open()) return false;
    try { this.ws.send(JSON.stringify(body)); } catch (e) { return false; }
    return true;
  };

  // A phrase starts: its id, the microphone, and who hears its answer.
  WakeStream.prototype.begin = function (id, mic, handler) {
    var body = { phrase: id, mic: mic || '' };
    if (this.v.heardLang) body.language = this.v.heardLang;
    if (!this.text(body)) return false;
    this.handlers[id] = handler;
    return true;
  };

  // One chunk as 16 kHz 16-bit mono, what the detector scores; false when not sent.
  WakeStream.prototype.audio = function (samples, rate) {
    if (!this.open()) return false;
    try { this.ws.send(wav([samples], rate).slice(44)); } catch (e) { return false; }
    return true;
  };

  WakeStream.prototype.end = function (id) {
    return this.text({ end: id });
  };

  // One phrase, with a speech recognizer's shape (start, abort, onresult, onerror,
  // onend, plus onspeechstart), which `run` drives. It
  // ends after one transcribed phrase, or after 8 s with no speech.
  function HostRecognition(v) {
    this.v = v;
    this.done = false;
  }

  // The name woke this waiting phrase, or its stream is sure of it (#4960): what
  // follows is the owner's message, until this listener ends.
  HostRecognition.prototype.called = function () {
    return !this.aborted && !!(this.woken || this.beepedAt || this.named);
  };

  // The one night rule (#4368): a listener nobody tapped for — waiting for the name,
  // after a reply or over a reading (`unasked`) — hears nothing at a kiosk's night, however long
  // it has run: no sound joins a phrase, and nothing it holds goes to the detector
  // or Whisper. A tap's listener, and the reply read aloud, go on as by day.
  HostRecognition.prototype.hushed = function () {
    return !!this.unasked && quietNight();
  };

  HostRecognition.prototype.start = function () {
    var self = this;
    var v = this.v;
    if (!v.capture) {
      if (!v.captureReady) throw new Error('no microphone');
      v.captureReady.then(function () { if (!self.done && v.capture) self.start(); });
      return;
    }
    var cap = v.capture;
    var chunkMs = 4096 * 1000 / cap.rate;
    if (this.streams() && !v.stream) v.stream = new WakeStream(v);
    var before = [];
    // Only where the detector decides: Whisper writing the room's talk before the
    // phrase could find a name in it (#4824 helpers).
    var keepBefore = v.purpose === 'wake' && this.wake() === 'detector'
      ? Math.max(BEFORE_CHUNKS, Math.ceil(WAKE_BEFORE_MS / chunkMs)) : BEFORE_CHUNKS;
    // How much longer than 4 chunks this phrase's start runs, for `saidAfterName`.
    this.beforeMs = 0;
    var phrase = [];
    var quiet = 0;
    var waited = 0;
    var sound = 0;
    var softFor = 0;
    // Where in the phrase its last full-level chunk ended (#4804): soft sound or noise
    // after the name is no sentence.
    var loudTo = 0;
    var asked = 0;
    var asking = false;
    var deaf = false;
    // The pause check (#4789): its own flag, so a tail check in flight never lets a
    // pause end unasked; `pauseId` makes an answer stale once sound comes back.
    var pausing = false;
    var pauseId = 0;
    var pauseTimer = null;
    var pauseSound = false;
    // Only while listening for a message or an answer, or once the name was heard
    // inside this phrase: waiting for the name ends a phrase on its level, as before.
    function checksPause() { return v.purpose !== 'wake' || self.woken; }
    // Each pause the host heard speech in: a tail check asked before it is stale.
    var spoke = 0;
    // Not while Whisper hears every waiting phrase: more, shorter ones are more work.
    var checksTalk = v.purpose !== 'wake' || this.wake() === 'detector';
    // The room's level outlives each listener, on the microphone it was heard by.
    var gate = cap.gate || (cap.gate = new Gate(chunkMs));
    function feed(samples) {
      if (self.done) return;
      if (self.hushed()) {
        phrase = []; before = []; waited = 0; asked = 0; self.early = null;
        if (pausing) { pausing = false; pauseId += 1; clearTimeout(pauseTimer); }
        return;
      }
      if (self.onchunk) self.onchunk(samples, cap.rate);
      self.fedAt = Date.now();
      var heard = level(samples);
      var loud = gate.loud(heard, phrase.length > 0);
      if (!phrase.length) {
        before.push(samples);
        if (before.length > keepBefore) before.shift();
        waited += chunkMs;
        // Any sound starts a phrase, so a short "ei" is kept: the host's VAD, not
        // this level check, tells a word from a click or a cough.
        if (loud) {
          // Once the name is heard, the next phrase is the message: 4 chunks, as before.
          phrase = before.slice(self.woken ? -BEFORE_CHUNKS : -keepBefore);
          before = [];
          self.beforeMs = Math.max(0, phrase.length - BEFORE_CHUNKS) * chunkMs;
          self.streamStart(phrase, cap.rate);
          loudTo = phrase.length * chunkMs;
          sound = chunkMs;
          self.heardSound = true;
          if (self.onspeechstart) self.onspeechstart();
        } else if (waited >= (self.woken ? self.wokeAt + WOKEN_WAIT_MS : HOST_NO_SPEECH_MS)) {
          self.finish(null);
        }
        self.waited = waited;
        return;
      }
      phrase.push(samples);
      self.streamChunk(samples, cap.rate);
      // Soft words, such as the end of a sentence said more quietly (#4026), are
      // under half the speaker's level yet no pause: they keep the phrase going, but
      // only for HOST_SOFT_MS after the last full-level chunk, so music or traffic
      // after the words cannot hold it open to its cap. Steady noise is a pause at
      // once (`flat`). Soft sound past that may still hold words the early pass did
      // not hear (`late`): at the phrase's end the speech service checks (#4540).
      var soft = !loud && gate.sound(heard) && !gate.flat();
      softFor = loud ? 0 : softFor + chunkMs;
      var goesOn = loud || (soft && softFor <= HOST_SOFT_MS);
      quiet = goesOn ? 0 : quiet + chunkMs;
      // Sound came back inside the pause: the early words are not the phrase's, and a
      // pause check in flight is about a pause that is over.
      if (goesOn && self.early) self.early = null;
      if (goesOn) {
        pauseSound = false;
        if (pausing) { pausing = false; pauseId += 1; clearTimeout(pauseTimer); }
      } else if (heard >= PAUSE_SOUND_LINE) {
        pauseSound = true;
      }
      if (loud) self.late = false;
      else if (soft && !goesOn) self.late = true;
      if (loud) {
        loudTo = phrase.length * chunkMs;
        sound += chunkMs;
      }
      var paused = quiet >= HOST_PAUSE_MS;
      // The longer start is not the speaker's time: the cap and the talk check count
      // from where 4 chunks before would have started it.
      var full = phrase.length * chunkMs - self.beforeMs >= HOST_PHRASE_MAX_MS;
      if (paused && !full && checksPause() && !deaf && (pausing || pauseSound)) {
        // The host's answer ends the phrase or keeps it going; chunks join meanwhile.
        if (!pausing) askPause(1);
      } else if (paused || full) {
        endPhrase(phrase);
        return;
      }
      var long = phrase.length * chunkMs;
      if (long - self.beforeMs >= TALK_FROM_MS && long - asked >= TALK_CHECK_MS && checksTalk && !asking && !deaf) {
        asking = true;
        asked = long;
        askTalk(phrase);
      }
      // Recognized early in the pause (#3765), soft sound or not (#4540); only quiet
      // and soft sound join the phrase after it.
      if (quiet >= HOST_EARLY_MS && !self.early && self.recognizesEarly()) {
        self.early = self.earlyPass(phrase, cap.rate);
      }
    }
    function endPhrase(chunks) {
      if (quiet >= HOST_PAUSE_MS) gate.paused();
      // How far into the phrase full-level sound went (#4804): its closing pause and
      // the soft tail before it are left out.
      self.soundedMs = Math.min(Math.max(0, chunks.length * chunkMs - quiet), loudTo);
      self.endedAt = Date.now() - quiet;
      self.capped = quiet < HOST_PAUSE_MS;
      self.finish(chunks);
    }
    // Whether the pause that would end the phrase holds speech (#4789). Its answer
    // covers only the chunks it heard (`upTo`): a "no" with any chunk after
    // them asks about the newest, and after PAUSE_ROUNDS the phrase ends with every
    // chunk heard. Any failure ends it as the level would have, and nothing in this
    // phrase asks the host again.
    function askPause(round) {
      pausing = true;
      pauseId += 1;
      var id = pauseId;
      var mine = phrase;
      var upTo = phrase.length;
      var clip = phrase.slice(-(Math.ceil(HOST_PAUSE_MS / chunkMs) + 1));
      function settle(found) {
        if (self.done || self.aborted || phrase !== mine || id !== pauseId) return;
        clearTimeout(pauseTimer);
        pausing = false;
        pauseId += 1;
        if (!found) { deaf = true; endPhrase(phrase); return; }
        if (found.speech) {
          // Words in the pause: the phrase goes on as if the sound never stopped.
          quiet = 0;
          spoke += 1;
          pauseSound = false;
          self.early = null;
          return;
        }
        // The chunks after the window join the phrase: words in them under the room's
        // line would not start the next one, so carrying them could lose them.
        if (phrase.length > upTo && round < PAUSE_ROUNDS) { askPause(round + 1); return; }
        // Unchecked chunks may hold words the early pass never heard: hear it all.
        if (phrase.length > upTo) self.early = null;
        endPhrase(phrase);
      }
      pauseTimer = setTimeout(function () { settle(null); }, PAUSE_CHECK_MS);
      fetch('/api/speech/talk', {
        method: 'POST', headers: { 'Content-Type': 'audio/wav' }, body: wav(clip, cap.rate)
      }).then(function (response) {
        if (!response.ok) throw new Error('talk ' + response.status);
        return response.json();
      }).then(function (found) {
        settle(found && typeof found.speech === 'boolean' ? found : null);
      }).catch(function () { settle(null); });
    }
    // Whether the host hears speech in the phrase's last moments; no answer leaves the
    // phrase to its level and its cap.
    function askTalk(mine) {
      // A word may start just as the check runs: the chunks from here on go to the next
      // listener instead, whole.
      var upTo = mine.length - Math.ceil(TALK_CARRY_MS / chunkMs);
      var at = Date.now();
      var since = spoke;
      var tail = mine.slice(-Math.ceil(TALK_TAIL_MS / chunkMs));
      var askedMs = mine.length * chunkMs;
      fetch('/api/speech/talk', {
        method: 'POST', headers: { 'Content-Type': 'audio/wav' }, body: wav(tail, cap.rate)
      }).then(function (response) {
        if (!response.ok) throw new Error('talk ' + response.status);
        return response.json();
      }).then(function (found) {
        asking = false;
        if (self.done || self.aborted || phrase !== mine || found.speech !== false) return;
        // A pause already begun ends the phrase itself, its early pass kept; words a
        // pause check heard since the tail was taken outweigh its "no".
        if (quiet || spoke !== since) return;
        self.endedAt = at - TALK_TAIL_MS;
        self.noise = true;
        // Its last TALK_TAIL_MS held no speech, and the chunks past `upTo` go on to
        // the next listener (#4804).
        self.soundedMs = Math.min(Math.max(0, askedMs - TALK_TAIL_MS), upTo * chunkMs, loudTo);
        cap.carry = phrase.slice(upTo);
        self.finish(phrase.slice(0, upTo));
      }).catch(function () { asking = false; deaf = true; });
    }
    cap.sink = feed;
    // The phrase so far, for a check that does not end it (#3449).
    self.sofar = function () { return phrase.slice(); };
    // A browser that suspends audio (a phone's background tab) stops the samples:
    // that ends this listener with an error, which hidden pauses voice mode.
    self.fedAt = Date.now();
    var watch = setInterval(function () {
      if (self.done) { clearInterval(watch); return; }
      if (Date.now() - self.fedAt < HOST_STALL_MS) return;
      clearInterval(watch);
      self.done = true;
      // A night's hushed listener takes no samples by design: not a broken microphone.
      self.stalled = !self.hushed();
      if (cap.sink === feed) cap.sink = null;
      if (!document.hidden && v.audio.resume) v.audio.resume();
      if (self.onerror) self.onerror({ error: 'audio-stalled' });
      self.end();
    }, 1000);
    var carried = cap.carry;
    cap.carry = [];
    cap.keep = false;
    // Words said while a slow host heard the last phrase arrive here all at once
    // (#5161). A listener that ends inside them (a phrase, or 8 s of quiet with none)
    // leaves the rest for the next one, ahead of anything heard since: before, the
    // rest was dropped, and a clause in the middle of a message went missing after the
    // speech service restarted. An aborted listener and the night rule still drop it.
    var fed = 0;
    while (fed < carried.length && !self.done) feed(carried[fed++]);
    // Held audio it heard counts as time listened: four 8 s quiet stretches in it are
    // no broken microphone, though they end in a moment (#5161 review).
    self.replayedMs = fed * chunkMs;
    if (fed < carried.length && !self.aborted && !self.hushed() && !cap.sink) {
      cap.carry = carried.slice(fed).concat(cap.carry);
      // Sound that comes before the next listener starts joins the rest, after it.
      cap.keep = true;
    }
  };

  HostRecognition.prototype.finish = function (phrase) {
    var self = this;
    var cap = this.v.capture;
    this.done = true;
    if (cap.sink) cap.sink = null;
    if (this.hushed()) { this.end(); return; }
    if (!phrase) {
      if (this.woken) this.heard(wakeWord().name, true);
      this.end();
      return;
    }
    // Words said while this phrase is transcribed wait for the next listener.
    cap.keep = true;
    var v = this.v;
    // A waiting phrase is now checked for the wake word, until this listener ends.
    if (v.mode === 'waiting') checking(this, true);
    var streamed = this.streamed;
    // Only a phrase streamed whole is ended there: the deck scores and logs no
    // phrase with a gap, and its clip decides it instead.
    if (streamed && !(streamed.whole && v.stream && v.stream.end(streamed.id))) {
      streamed.whole = false;
    }
    if (this.woken) {
      var heardBody = wav(phrase, cap.rate);
      // Kept, so a socket lost before `done` still logs it with a clip.
      if (streamed) streamed.body = heardBody;
      // Woken by the stream, with its answer lost: the clip only logs it (#4539).
      if (streamed && !streamed.whole) this.clipStreamed(streamed, heardBody);
      if (streamed && streamed.nameOnly && !this.saidAfterName(streamed.at)) {
        this.listenAfterName();
        return;
      }
      this.afterWindow(heardBody);
      return;
    }
    var wake = this.wake();
    var body = wav(phrase, cap.rate);
    if (wake === 'whisper' && this.early) { this.fromEarly(body); return; }
    if (wake === 'whisper') {
      this.way = this.noEarly();
      this.transcribe(body);
      return;
    }
    // Waiting (#3476): the phrase is named, so the wake log can join what the
    // detector and Whisper each made of it; a streamed one keeps its stream's name.
    var id = streamed ? streamed.id : wakeLogId();
    var ended = Date.now();
    var url = '/api/speech/wake?id=' + id + madeQuery() + wakeQuery() + langQuery(v) + micQuery(body);
    var init = { method: 'POST', headers: { 'Content-Type': 'audio/wav' }, body: body };
    if (wake === 'shadow') {
      fetch(url, init).catch(function () { /* only logged */ });
      this.transcribe(body, { id: id, ended: ended });
      return;
    }
    if (streamed) {
      streamed.body = body;
      // Not whole: a clip, which `clipped` keeps any late answer of the stream from.
      if (!streamed.whole) { this.clipStreamed(streamed); return; }
      // The stream answers it (#4539): its `done`, or a clip if none comes.
      if (!streamed.confirming) {
        streamed.timer = setTimeout(function () { self.clipStreamed(streamed); }, STREAM_DONE_MS);
      }
      return;
    }
    this.askDetector(body, id, ended);
  };

  // A waiting phrase sent whole to the wake word detector, as a clip (#3476).
  HostRecognition.prototype.askDetector = function (body, id, ended) {
    var self = this;
    var v = this.v;
    var url = '/api/speech/wake?id=' + id + madeQuery() + wakeQuery() + langQuery(v) + micQuery(body);
    var init = { method: 'POST', headers: { 'Content-Type': 'audio/wav' }, body: body };
    // Not woken, nothing more happens to the phrase; woken with nothing after it, it
    // is the wake word alone. A detector that cannot answer leaves "Alexa" to
    // Whisper; "Hey Jarvis" is heard as words only with a sentence after it
    // (`saidAfterName`, #4804), else it listens for the next phrase.
    var stopWatch = this.watchAnswer();
    hostRequest(v, url, init, function () { return !self.aborted; }, function () {
      if (v.mode === 'waiting') showStatus(waitingLine());
    }).then(function (response) {
      stopWatch();
      return response.json();
    }, function (error) {
      stopWatch();
      throw error;
    }).then(function (found) {
      if (self.aborted) return;
      if (!found.woken || self.hushed()) { self.end(); return; }
      self.named = true;
      // Silero's own "speech after the name" must agree with the length (#4804).
      if (found.name_only && !(found.speech_after && self.saidAfterName())) {
        self.listenAfterName();
        return;
      }
      if (!found.speech_after) { self.heard(wakeWord().name, true); self.end(); return; }
      // A wake the host confirmed by hearing the name (#4372) carries the phrase's
      // words already: they are not asked for again.
      self.transcribe(body, { id: id, ended: ended, detected: true },
        found.heard ? Promise.resolve(found.heard) : null);
    }).catch(function () {
      if (self.aborted) return;
      if (wakeWord() === WAKE_WORDS.jarvis) { self.listenAfterName(); return; }
      self.transcribe(body, { id: id, ended: ended });
    });
  };

  // Whether a phrase "Hey Jarvis" woke on goes on past the name with a sentence
  // (#4804): `at`, the stream's crossing in seconds into the phrase, when known. A
  // phrase cut by a tap has no measure and counts as the name alone.
  // One that does is heard whole, and must then hold the name in Whisper's words
  // (`heard`): one that does not ("Harvest.") was the name and noise.
  HostRecognition.prototype.saidAfterName = function (at) {
    if (typeof this.soundedMs !== 'number') return false;
    var name = typeof at === 'number' && at >= 0 ? at * 1000 : NAME_ENDS_MS + (this.beforeMs || 0);
    var said = this.soundedMs - name >= SAID_AFTER_NAME_MS;
    if (said) this.nameFirst = true;
    return said;
  };

  // "Hey Jarvis" said alone (#4788; one with a sentence after it, #4804, goes to
  // Whisper whole): its phrase never goes to Whisper, which wrote the name said
  // alone as "Harvest." or "Hate armies!" and sent that. It listens for the
  // next phrase. One beep per wake (#4902): the stream's beep on the name, when it
  // gave one, stands for the listening beep, which came a second time right after
  // it; a clip the detector woke on had no beep yet and gets the listening one.
  HostRecognition.prototype.listenAfterName = function () {
    if (this.hushed()) { this.end(); return; }
    this.heard(wakeWord().name, true);
    this.end();
  };

  // A phrase heard after a window woke (#3842): the name was heard already, so it
  // goes straight to Whisper, and one with no words is the name alone.
  HostRecognition.prototype.afterWindow = function (body) {
    var self = this;
    var v = this.v;
    if (this.hushed()) { this.end(); return; }
    this.request(body).then(function (heard) {
      if (self.aborted) return;
      var text = (heard.text || '').trim();
      if (text) v.lang = v.heardLang = v.always || wordsLanguage(text) || (heard.language === 'fi' ? 'fi' : 'en');
      self.heard(text || wakeWord().name, true, text ? doubtSpans(text, heard.segments) : [], heard.ms);
      self.end();
    }, function () {
      if (self.aborted) return;
      self.heard(wakeWord().name, true);
      self.end();
    });
  };

  // The early pass of the phrase so far (#3765): its own id, so the bench line the
  // whole phrase may later replace is named (#4540), and its clip's length, so the
  // speech service can tell whether speech came after it. `failed` once it has.
  HostRecognition.prototype.earlyPass = function (phrase, rate) {
    var samples = 0;
    phrase.forEach(function (chunk) { samples += chunk.length; });
    var id = phraseId(Date.now());
    // Asked once: a pass with no answer in HOST_ANSWER_MS, or refused, counts as
    // failed, and the whole phrase is heard instead, with its own retries.
    var early = this.request(wav(phrase, rate), '&id=' + id, true);
    early.id = id;
    early.seconds = samples / rate;
    early.catch(function (error) { early.failed = error; });
    return early;
  };

  // A phrase's words when it had an early pass (#4540). With only quiet after it, the
  // early words are the phrase's. With soft sound after it, the whole phrase goes to
  // the speech service once, marked with the early clip: with no new speech in it the
  // service says to reuse the early words, else it hears the whole phrase. An early
  // pass that failed, before or after that, has the whole phrase heard once instead,
  // its bench line replacing the early one. That send is the failed pass's retry, so
  // a stall or a crash says so as a retried request would (#3424, #3969).
  HostRecognition.prototype.fromEarly = function (body) {
    var self = this;
    var early = this.early;
    var words = early;
    this.way = 'early';
    if (early.failed) {
      words = Promise.reject(early.failed);
    } else if (this.late) {
      this.way = 'checked';
      words = this.request(body, '&early=' + early.id + '&early_s=' + early.seconds.toFixed(3), true)
        .then(function (heard) {
          if (heard.reuse) return early;
          self.way = 'tail';
          return heard;
        });
    }
    words.then(function (heard) {
      if (!self.aborted) self.transcribe(body, null, Promise.resolve(heard));
    }, function (error) {
      if (self.aborted) return;
      self.way = 'failed';
      if (error && !error.final && voice === self.v) {
        showStatus(error.name === 'AbortError' ? 'No answer from the deck · trying again…'
          : 'Speech service restarting · trying again…');
      }
      self.transcribe(body, null, null, '&replaces=' + early.id);
    });
  };

  // Why a message phrase had no early pass, for the voice log (#4540).
  HostRecognition.prototype.noEarly = function () {
    if (!this.recognizesEarly()) return this.v.purpose === 'question' ? 'question' : 'other';
    // A phrase that ends on its own always has one: sound coming back drops it, and
    // the next 0.3 s of pause makes another.
    return this.noise ? 'noise' : this.capped ? 'cap' : 'cut';
  };

  // Whether this listener streams its phrases (#4539): the wait for the name where
  // the detector decides, not a reading's overhearing.
  HostRecognition.prototype.streams = function () {
    var v = this.v;
    return !this.waking && v.purpose === 'wake' && v.wake === 'detector' && v.rec === this;
  };

  // A phrase starts: its chunks so far go to the stream, when it is open.
  HostRecognition.prototype.streamStart = function (chunks, rate) {
    var v = this.v;
    var self = this;
    this.streamed = null;
    if (!this.streams() || !v.stream || this.hushed()) return;
    var s = { id: wakeLogId(), whole: true };
    var handler = {
      woken: function (msg) { self.streamWoken(s, msg); },
      sure: function () { self.beepEarly(s); },
      confirming: function () {
        s.confirming = true;
        clearTimeout(s.timer);
      },
      done: function (msg) {
        s.answered = true;
        clearTimeout(s.timer);
        if (msg.woken) { self.streamWoken(s, msg); return; }
        if (s.woke || s.clipped || !s.body || self.aborted) return;
        self.end();
      },
      lost: function () {
        if (s.answered) return;
        s.whole = false;
        clearTimeout(s.timer);
        if (s.body) self.clipStreamed(s);
      }
    };
    var mic = chunks[0] && chunks[0].mic;
    if (!v.stream.begin(s.id, mic, handler)) return;
    this.streamed = s;
    chunks.forEach(function (chunk) { self.streamChunk(chunk, rate); });
  };

  HostRecognition.prototype.streamChunk = function (samples, rate) {
    var s = this.streamed;
    if (!s || !s.whole) return;
    if (!this.v.stream || !this.v.stream.audio(samples, rate)) s.whole = false;
  };

  // The stream is sure of the name, with speech recognition still checking it
  // (#4614; only where `[speech] wake_sure` is set, empty by default since #4779): the beep now, the listening once that says yes. Words
  // said meanwhile are kept (`Capture`). A no takes back nothing: it goes on waiting.
  HostRecognition.prototype.beepEarly = function (s) {
    if (this.beepedAt || s.woke || s.clipped || this.aborted || this.hushed() || quietNight()) return;
    this.beepedAt = Date.now();
    soundMic(this.v, 880, 'the name heard: listening started');
  };

  // The stream heard the name: the beep now, before the phrase ends, unless it was
  // given already. What follows in the phrase is the message, heard whole at its end
  // as after a reading's window, except after "Hey Jarvis" (`name_only`, #4788)
  // with no sentence after it (`saidAfterName`, #4804), which listens for the next
  // phrase instead.
  HostRecognition.prototype.streamWoken = function (s, msg) {
    var v = this.v;
    if (s.woke || s.clipped || this.aborted || this.hushed() || quietNight()) return;
    s.woke = true;
    s.nameOnly = !!(msg && msg.name_only);
    // Where the name crossed, so a sentence after it is told from the name alone.
    if (msg && typeof msg.at === 'number') s.at = msg.at;
    clearTimeout(s.timer);
    this.woken = true;
    this.wokeAt = this.waited || 0;
    if (!this.beepedAt) {
      this.beepedAt = Date.now();
      soundMic(v, 880, 'the name heard: listening started');
    }
    showStatus('Listening…');
    // The phrase had ended, waiting for this answer: it is heard now.
    if (s.body && s.nameOnly && !this.saidAfterName(s.at)) { this.listenAfterName(); return; }
    if (s.body) this.afterWindow(s.body);
  };

  // A streamed phrase with no answer goes as a clip. One the stream already woke on
  // has beeped and is being heard: its clip only puts it in the wake log, and its
  // answer is not acted on, so nothing beeps or listens twice.
  HostRecognition.prototype.clipStreamed = function (s, body) {
    if (s.clipped || s.answered) return;
    s.clipped = true;
    clearTimeout(s.timer);
    body = body || s.body;
    if (s.woke) {
      fetch('/api/speech/wake?id=' + s.id + madeQuery() + wakeQuery() + langQuery(this.v) + micQuery(body), {
        method: 'POST', headers: { 'Content-Type': 'audio/wav' }, body: body
      }).catch(function () { /* only logged */ });
      return;
    }
    if (this.aborted) return;
    this.askDetector(body, s.id, Date.now());
  };

  // Only listening for a message recognizes early (#3765): not a question box, the
  // wait for "Hey Jarvis", or talk heard over a reading.
  HostRecognition.prototype.recognizesEarly = function () {
    var v = this.v;
    return v.rec === this && (v.purpose === 'answer' || v.purpose === 'turn');
  };

  // Who hears the phrase: Whisper alone, or the wake word detector first. Over a
  // reading in Jarvis mode, `waking` says (#3798).
  HostRecognition.prototype.wake = function () {
    if (this.waking) return this.waking;
    return this.v.purpose === 'wake' ? this.v.wake : 'whisper';
  };

  // While the host is asked about a phrase: a slow answer asks whether the model is
  // still loading, and says so (#3766); one slower still says the page is waiting
  // rather than listening (#3969). Returns the function that ends the watch.
  HostRecognition.prototype.watchAnswer = function () {
    var self = this;
    var v = this.v;
    return shared.watchSlow(function () { return self.aborted; }, function (seconds, loading) {
      if (loading) {
        self.loading = true;
        self.waiting = false;
        loadingStatus(v);
      } else if (seconds >= HOST_WAIT_SHOWN_S && !self.waiting) {
        self.loading = false;
        self.waiting = true;
        if (voice === v && listeningMode(v)) showStatus(WAITING_FOR_DECK);
        self.waitBeep();
      } else if (seconds >= HOST_WAIT_SHOWN_S) {
        self.waitBeep();
      } else if (!seconds && (self.loading || self.waiting)) {
        self.loading = self.waiting = false;
        listeningStatus(v);
      }
    });
  };

  // The waiting beep (#4981), at most once per WAIT_TONE_EVERY_MS for the voice
  // session: its clock is on `v`, not the recognizer, as each listening turn and
  // each overheard reading has a recognizer of its own and their requests can wait
  // together. A wait that ends does not reset it, so one still waiting beside it
  // keeps the spacing.
  HostRecognition.prototype.waitBeep = function () {
    var v = this.v;
    if (voice !== v || !listeningMode(v)) return;
    var now = Date.now();
    if (v.waitBeeped && now - v.waitBeeped < WAIT_TONE_EVERY_MS) return;
    v.waitBeeped = now;
    tone(WAIT_TONE);
  };

  // The host's answer for a recorded phrase, as a promise of its JSON. `extra` is more
  // of the query, starting with `&`.
  // `once`: no retry, for a pass that has a fallback of its own (#4540).
  HostRecognition.prototype.request = function (body, extra, once) {
    var self = this;
    var v = this.v;
    warmFast(v);
    // The language of the last words the host made out, once there are some: the
    // first phrase is the host's own call.
    var hint = v.heardLang ? '&language=' + v.heardLang : '';
    var stopWatch = this.watchAnswer();
    // `source` keeps the phrase for the speech bench as voice mode's (#3934).
    // A retry keeps `made`, and is logged with the whole wait (#4981).
    var made = madeQuery();
    var asked = hostRequest(v, '/api/speech/transcribe?source=voice' + hint + made + (extra || '') + micQuery(body), {
      method: 'POST', headers: { 'Content-Type': 'audio/wav' }, body: body
    }, function () { return !self.aborted; }, function () {
      if (v.mode === 'listening') showStatus(v.purpose === 'question' ? 'Listening for your answer…' : 'Listening…');
    }, once ? 0 : undefined).then(function (response) {
      stopWatch();
      return response.json();
    }, function (error) {
      stopWatch();
      throw error;
    });
    // An early pass dropped as sound came back fails unseen.
    asked.catch(function () { /* the phrase's own pass reports it */ });
    return asked;
  };

  // The host's words for a phrase. `wake` names a waiting phrase for the wake log,
  // and says whether the detector already woke on it; `asked` is a request already
  // made for it, `body` the whole phrase, sent again if that fails while the model
  // loads; `extra`, more of the query for the phrase's own request.
  HostRecognition.prototype.transcribe = function (body, wake, asked, extra) {
    var self = this;
    var v = this.v;
    if (this.hushed()) { this.end(); return; }
    (asked || this.request(body, extra)).then(function (heard) {
      var text = (heard.text || '').trim();
      if (self.aborted) { logDropped(v, text, 'listening had stopped'); return; }
      if (wake) logWake(wake, text);
      // A fragment of junk is no words at all (#3934).
      var junk = text && fragment(v, text, heard);
      if (junk) { logDropped(v, text, 'a fragment of junk'); text = ''; }
      if (!text && heard.other_voice) logDropped(v, '', "another person's voice", true);
      if (text) {
        // Whisper can call English sound Finnish and still write English words: the
        // words win.
        v.lang = v.heardLang = v.always || wordsLanguage(text) || (heard.language === 'fi' ? 'fi' : 'en');
        self.heard(text, !!(wake && wake.detected), doubtSpans(text, heard.segments), heard.ms);
      } else if (junk || heard.other_voice) sayAgain(v, self);
      self.end();
    }).catch(function () {
      if (self.aborted) return;
      modelLoading().then(function (loading) {
        if (self.aborted) return;
        self.loadingTries = (self.loadingTries || 0) + 1;
        if (loading && self.loadingTries <= LOADING_RETRIES) {
          loadingStatus(v);
          setTimeout(function () { if (!self.aborted) self.transcribe(body, wake, null, extra); }, LOADING_RETRY_MS);
          return;
        }
        logDropped(v, '', 'the speech service did not answer', true);
        if (self.onerror) self.onerror({ error: 'host-failed' });
        self.end();
      });
    });
  };

  // Words came while it listens but were let go of, or were only the name (#5628): the
  // high beep again and the whole time to say them once more, or the owner cannot tell
  // they were lost. At most AGAIN_MAX times a listening, so talk in the room does not
  // keep it open.
  var AGAIN_MAX = 2;
  function sayAgain(v, rec) {
    if (voice !== v || v.rec !== rec || v.mode !== 'listening' || v.doneTap || v.boxWaits || heard(v)) return;
    if (v.again >= AGAIN_MAX) return;
    v.again += 1;
    soundMic(v, 880, 'words let go of, listening on');
    idle(v);
  }

  // Whether the speech service says it is still loading its model (#3766): false
  // when it says it is loaded, or cannot be asked at all.
  function modelLoading() {
    return fetch('/api/speech/status').then(function (response) {
      return response.ok ? response.json() : null;
    }).then(function (state) {
      return !!state && state.loaded === false;
    }, function () { return false; });
  }

  function loadingStatus(v) {
    if (voice === v && (v.mode === 'listening' || v.mode === 'waiting')) showStatus(LOADING_MODEL);
  }

  function listeningStatus(v) {
    if (voice !== v) return;
    if (v.mode === 'listening') showStatus(v.purpose === 'question' ? 'Listening for your answer…' : 'Listening…');
    else if (v.mode === 'waiting') showStatus(waitingLine());
  }

  // One phrase's words, as a recognizer's final result. `woke`: the detector heard
  // the wake word in it, whatever Whisper wrote; `doubts`: where the parts Whisper
  // doubted sit in `text`.
  HostRecognition.prototype.heard = function (text, woke, doubts, ms) {
    // Every result comes through here: one that comes back into the night, for a
    // phrase heard before it, is dropped too (#4368).
    if (this.hushed()) { logDropped(this.v, text, 'quiet hours'); return; }
    // This phrase's own beep stands for the one before listening (#4539).
    // A "Hey Jarvis" phrase heard whole for its sentence (#4804) whose words do not
    // start with the name: Whisper misspelt the name ("Ei Charmis, voisit …" lost a
    // 14 s message on 28 Nov, #4825), so a sentence's worth of words is the message,
    // without the misspelt name before its first mark. A few words ("Harvest.") were
    // the name and noise: it clears the stream's early beep, so the listening beep
    // plays after its spoken line (`woken`), unlike the name alone in
    // `listenAfterName`, and the log says why.
    if (this.nameFirst && woke && !findName(text, true)) {
      var misheard = misheardName(text, doubts);
      if (misheard) {
        text = misheard.text;
        doubts = misheard.doubts;
      } else {
        logDropped(this.v, text, 'the name alone, misheard');
        // Waiting, it says it did not catch the words before it listens (#4825).
        this.v.misheard = true;
        text = wakeWord().name;
        doubts = [];
        this.beepedAt = 0;
        this.v.beeped = 0;
      }
    }
    if (this.beepedAt) this.v.beeped = this.beepedAt;
    var result = [{ transcript: text }];
    result.isFinal = true;
    result.woke = woke;
    // How long the host's speech model took over it (#4360), for the voice log, and
    // how its words were made, or why it had no early pass (#4540).
    result.stt = typeof ms === 'number' ? ms : null;
    result.early = this.way || null;
    result.doubts = doubts || [];
    if (this.onresult) this.onresult({ resultIndex: 0, results: [result] });
  };

  // A phrase the detector woke on, heard whole for its sentence, whose words lack the
  // name (#4825): at least MISHEARD_MIN_WORDS words are a message. When one of its
  // first two words is spelt close to the name ("Ei Charmis, …", "Hei Harvis …"),
  // it and the words before it go; any other opening word ("Okay, …", "No, …") is
  // the owner's and stays. Null for fewer words: the name and noise.
  var MISHEARD_MIN_WORDS = 4;
  var NAME_EDITS = 3;
  // One opening word with the marks and spaces around it (". Ei, …" too).
  var OPENING = /^[\s,.!?:;-]*([^\s,.!?:;-]+)[\s,.!?:;-]*/;
  function misheardName(text, doubts) {
    if (words(text).length < MISHEARD_MIN_WORDS) return null;
    var message = misspeltCall(text, doubts);
    if (message && words(message.text).length >= 2) return message;
    return { text: text.trim(), doubts: doubts || [] };
  }

  // `text` without a misspelt call among its first two words ("Ei Charmis, …"), and
  // its doubts; empty when that call was all of it. Null when neither is spelt close
  // to the name.
  function misspeltCall(text, doubts) {
    var one = OPENING.exec(text);
    var two = one && OPENING.exec(text.slice(one[0].length));
    var first = one ? one[0].length : 0;
    var cut = two && nameLike(two[1]) ? first + two[0].length : one && nameLike(one[1]) ? first : 0;
    return cut ? cutCalls(text, doubts, cut, false) : null;
  }

  // A word within NAME_EDITS letters of the wake word and nearly as long: "Charmis",
  // "Harvest" for "jarvis"; "okay", "this", "yes" are not.
  function nameLike(word) {
    var said = (word || '').toLowerCase();
    var name = wakeWord().word;
    if (said.length < 4 || Math.abs(said.length - name.length) > 2) return false;
    var row = [];
    for (var j = 0; j <= name.length; j++) row.push(j);
    for (var i = 1; i <= said.length; i++) {
      var prev = row[0];
      row[0] = i;
      for (var k = 1; k <= name.length; k++) {
        var keep = row[k];
        row[k] = Math.min(row[k] + 1, row[k - 1] + 1, prev + (said[i - 1] === name[k - 1] ? 0 : 1));
        prev = keep;
      }
    }
    return row[name.length] <= NAME_EDITS;
  }

  // A phrase's words the page let go of without sending, and why (#4825): every
  // final result is either sent (`reportSent`) or saved here, so a lost message can
  // be traced in the voice log. Best effort.
  function logDropped(v, text, why, unheard) {
    text = (text || '').trim();
    if (!v || !v.key || (!text && !unheard)) return;
    try {
      fetch('/api/voice/sent', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
        body: JSON.stringify({ session_key: v.key, id: phraseId(Date.now()), dropped: text, why: why })
      }).catch(function () { /* only logged */ });
    } catch (e) { /* only logged */ }
  }

  // What Whisper made of a waiting phrase, for the wake log; best effort.
  function logWake(wake, text) {
    fetch('/api/speech/wake-log', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        id: wake.id, text: text, matched: wakeWord().re.test(text), ms: Date.now() - wake.ended,
        detected: !!wake.detected
      })
    }).catch(function () { /* only logged */ });
  }

  // Whether the phrase heard so far has words in it, without ending it: `done(true,
  // text)` or `done(false)`. A failed check counts as no words, so the send is not
  // held.
  HostRecognition.prototype.probe = function (done) {
    var self = this;
    var v = this.v;
    var cap = v.capture;
    var phrase = this.sofar ? this.sofar() : [];
    if (!cap || !phrase.length || this.hushed()) { done(false); return; }
    var hint = v.heardLang ? '&language=' + v.heardLang : '';
    // A probe is sent again whole once the phrase ends, so it is never kept (#3934).
    // The microphone rides along, so the owner check judges a short bit by its level.
    var body = wav(phrase, cap.rate);
    fetch('/api/speech/transcribe?source=probe' + hint + micQuery(body), {
      method: 'POST', headers: { 'Content-Type': 'audio/wav' }, body: body
    }).then(function (response) {
      if (!response.ok) throw new Error('speech ' + response.status);
      return response.json();
    }).then(function (heard) {
      var text = (heard.text || '').trim();
      done(!!text && !self.hushed(), text);
    }).catch(function () { done(false); });
  };

  // A tap meaning "done" (#3787): the phrase being said ends now, as if paused.
  // False when no phrase has started.
  HostRecognition.prototype.cut = function () {
    var phrase = !this.done && this.sofar ? this.sofar() : [];
    if (!phrase.length) return false;
    this.endedAt = Date.now();
    this.finish(phrase);
    return true;
  };

  HostRecognition.prototype.end = function () {
    var self = this;
    // The check ends once `onend` has acted on what it heard, so a wake goes straight
    // from checking to listening.
    setTimeout(function () {
      if (self.onend) self.onend();
      checking(self, false);
    }, 0);
  };

  HostRecognition.prototype.abort = function () {
    if (this.aborted) return;
    this.aborted = true;
    this.done = true;
    var cap = this.v.capture;
    if (cap) { cap.sink = null; cap.keep = false; cap.carry = []; }
    this.end();
  };

  function closeMicrophone(v) {
    v.micAsk = (v.micAsk || 0) + 1;
    if (v.stream) { v.stream.close(); v.stream = null; }
    if (v.capture) v.capture.close();
    v.capture = null;
    v.captureReady = null;
  }

  // Opened inside the 🎤 tap; listening waits for it.
  // Each open is numbered; closing the microphone (🎤 off, voice mode off) moves the
  // number on, so a permission that answers later stops its stream at once.
  // It opens plain, so the phone stays out of call mode, except with a Bluetooth
  // headset (`shared.micSettings`, #3842); the capture swaps its stream when one
  // connects or leaves (`Capture.rematch`).
  function openMicrophone(v) {
    var ask = v.micAsk = (v.micAsk || 0) + 1;
    function stale() { return voice !== v || v.micAsk !== ask; }
    v.captureReady = shared.micSettings().then(shared.openMic).then(function (opened) {
      if (stale()) { opened.stream.getTracks().forEach(function (t) { t.stop(); }); return; }
      v.capture = new Capture(v.audio, opened);
      // Device names show only once the microphone is allowed: look again.
      v.capture.rematch();
    }).catch(function () {
      if (stale()) return;
      survives(false);
      off('Microphone blocked');
    });
  }

  // ---- listening ----------------------------------------------------------

  // A chat kept "thinking" only by a helper agent or command it left running in the
  // background has ended its turn: its reply is read now, not when that work ends (#3529).
  function working() {
    var tag = document.querySelector(
      (onSide(voice) ? '[data-side-status]' : '#session-status') + ' .status-tag');
    return !!(tag && tag.classList.contains('thinking') && !tag.hasAttribute('data-background'));
  }

  function dictating() {
    return !!document.querySelector('[data-speech-button][aria-pressed="true"]');
  }

  function words(text) {
    return text.toLowerCase().replace(/[^\p{L}\p{N}\s]+/gu, ' ').trim().split(/\s+/)
      .filter(Boolean);
  }

  // Whether a reload for a new deploy must wait (base.html's `reloadWhenIdle`, #4645).
  // Never mid-sentence, the wake phrase included. Between sentences it goes ahead where
  // voice mode was seen to go on by itself after a reload; a browser that refuses sound
  // until a tap waits until someone touches the page, as they may be far from the phone.
  // carryOn starts it again. A kiosk reloads between sentences.
  window.AgentDeckVoiceHoldsReload = function () {
    // Pocket mode (#4792): a reload would bring the lit page back in the pocket, with
    // voice mode on or not.
    if (document.documentElement.classList.contains('pocket-on')) return true;
    if (conversing()) return true;
    var v = voice;
    if (!v || v.carrying) return !!v;
    if (v.mode === 'speaking' || v.speaking || v.relaying || v.replyDeadline || v.question ||
        v.jump || v.checks > 0 || (listeningMode(v) && (heard(v) || v.hearing))) return true;
    if (document.querySelector('[data-kiosk]')) return false;
    // Put away: the reload waits until the page is shown.
    if (document.hidden) return true;
    return !survivesReload() && Date.now() - touchedAt > AT_HAND_MS;
  };

  function heard(v) {
    return v.phrases.join(' ').trim();
  }

  // The owner is talking to voice mode, so nothing is read over them: words heard or
  // being heard while listening, or a waiting phrase the name woke (#4960). That one
  // stays in 'waiting' until it is heard and sent, though the beep already said
  // "listening"; a reply that landed meanwhile was read over the rest of it.
  function talking(v) {
    if (v.mode === 'listening') return !!(heard(v) || v.hearing || v.boxWaits);
    return v.mode === 'waiting' && !!v.rec && v.rec.called();
  }

  // Where the segments Whisper doubted sit in `text`, the host's words for a phrase,
  // as [start, end] pairs (#3817). `segments` are its parts in order, each
  // `{text, unsure}`; each is found after the one before, so the same words said
  // twice are told apart.
  function doubtSpans(text, segments) {
    var spans = [];
    var at = 0;
    (Array.isArray(segments) ? segments : []).forEach(function (segment) {
      var part = String((segment && segment.text) || '').trim();
      var found = part ? text.indexOf(part, at) : -1;
      if (found < 0) return;
      if (segment.unsure === true) spans.push([found, found + part.length]);
      at = found + part.length;
    });
    return spans;
  }

  // `spans` moved `by` characters and kept inside `length`, empty ones dropped.
  function moveSpans(spans, by, length) {
    var moved = [];
    (spans || []).forEach(function (span) {
      var start = Math.max(0, span[0] + by);
      var end = Math.min(length, span[1] + by);
      if (end > start) moved.push([start, end]);
    });
    return moved;
  }

  // The words after the wake word `name` found in `text`, and their doubts.
  function afterWake(text, doubts, name) {
    return cutCalls(text, doubts, name.index + name[0].length, false);
  }

  // `text` from `from` on without the wake word called at its start (said twice), or
  // with `ends` at its end too, and its doubts (#4645). Empty when it is only calls.
  function cutCalls(text, doubts, from, ends) {
    var call = wakeWord().calls;
    var tail = text.slice(from).replace(call.starts, '').replace(/^\s+/, '');
    var cut = text.length - tail.length;
    if (ends) tail = tail.replace(call.ends, '');
    var message = tail.trim();
    return { text: message, doubts: moveSpans(doubts, -cut, message.length) };
  }

  // A phrase's words joined to the ones heard so far, its doubts with them.
  function addPhrase(v, text, doubts) {
    var before = v.phrases.join(' ');
    var by = before.length + (v.phrases.length ? 1 : 0);
    v.phrases.push(text);
    v.doubts = (v.doubts || []).concat(moveSpans(doubts, by, by + text.length));
  }

  // `text` with each doubted span as "[unsure: …]" (#3817).
  function markUnsure(text, doubts) {
    var spans = (doubts || []).slice().sort(function (a, b) { return b[0] - a[0]; });
    var end = text.length;
    spans.forEach(function (span) {
      if (span[1] > end) return;  // overlaps one already marked
      text = text.slice(0, span[0]) + '[unsure: ' + text.slice(span[0], span[1]) + ']' +
        text.slice(span[1]);
      end = span[0];
    });
    return text;
  }

  function clearTimers(v) {
    clearTimeout(v.sendTimer);
    clearTimeout(v.giveUpTimer);
    clearTimeout(v.holdTimer);
    v.sendTimer = null;
    v.giveUpTimer = null;
    v.holdTimer = null;
  }

  // `purpose` is 'answer' (after a reply), 'turn' (while the agent works),
  // 'question' (a question box) or 'wake' (waiting for "Hey Jarvis" once no words
  // came for `v.idleMs`, listening through the host).
  function listen(purpose) {
    var v = current();
    if (!v) return;
    // A phrase still with the fast agent: its answer listens (#3444).
    if (v.relaying) { v.relayPurpose = purpose; return; }
    // A question box waits for the phrase still with the host (#5165): it is asked
    // instead, and waits on if that phrase is still out.
    if (v.boxWaits && questionForm()) { askWaitingBox(v, v.boxWaits); return; }
    // The deck chat's jump waited for its turn's reply to be read (#3816).
    if (v.jump && !working() && !v.question) { jumpNow(v); return; }
    var interrupted = v.interrupted;
    v.interrupted = '';
    var interruptedClock = v.interruptedClock;
    v.interruptedClock = null;
    // Only a beep this phrase's listener gave counts: one whose phrase went another
    // way (aborted, hushed) is stale by the next listen.
    var beeped = v.beeped && Date.now() - v.beeped < BEEP_FRESH_MS;
    v.beeped = 0;
    v.doneTap = false;
    // A tap on 🎤, or "Hey Jarvis" alone, listens for one message in any mode (#3540).
    // `v.once` says which, for the voice log (#6103).
    var once = v.once;
    v.once = false;
    var wasListening = v.mode === 'listening';
    // Woken over a 🔊 note read while it waited, it listens for the message (#3798).
    if (once && purpose === 'wake') purpose = working() ? 'turn' : 'answer';
    stopListening(v);
    // Words that waited for the fast agent went just now (#4541): its answer listens.
    if (v.relaying) { v.relayPurpose = purpose; return; }
    if (dictating()) { rest('Dictation is on'); return; }
    if (document.hidden && v.blocked.listen && !appHeadphones()) { background(v, 'listen'); return; }
    if (!appAllowsVoice()) { background(v, 'headphones'); return; }
    // "Hey Jarvis" is waited for only in voice mode proper, while 🎧 reads aloud
    // (#4201): with 🎧 off, where it would wait for the name 🎤 turns off instead, so
    // the branches below let go of the microphone, or rest on a question box.
    var open = purpose === 'question' && v.question && v.question.tapped;
    if (v.hears && !v.reads && !once && (purpose === 'wake' || !open)) {
      v.hears = false;
      v.after = false;
      remember(v);
      showMic(v);
      if (purpose === 'wake') purpose = working() ? 'turn' : 'answer';
    }
    // Listening openly answers a question box unasked; the room state waits for the
    // name and takes the words after it as the answer, by the owner's decision on
    // #3540, or for a tap on 🎤; with 🎤 off it rests until a tap answers it, also
    // on a box's next question after a tap that answered the last one turned 🎤 off
    // with 🎧 off (#4201 review).
    var asked = purpose === 'question' && !once && !(v.question && v.question.tapped);
    // After replies (#5628): the agent has spoken, so it listens without the name.
    var opens = afterReplies(v) && !once &&
      (asked ? !!v.due : v.due === 'now' || (purpose === 'answer' && !!v.due));
    // A reply to a night-time tap must not invite the room to speak.
    if (opens && quietNight()) {
      v.due = false;
      opens = false;
    }
    if (opens && purpose === 'wake') purpose = working() ? 'turn' : 'answer';
    if (asked && v.hears && !opens) purpose = 'wake';
    else if (purpose === 'question' && !once && !v.hears) {
      v.purpose = purpose;
      closeMicrophone(v);
      rest(TAP_TO_ANSWER);
      return;
    }
    // 🎤 off: the microphone is let go of, so the
    // browser's recording light goes out too; with 🎧 off as well, voice mode ends.
    if (purpose !== 'question' && !once && !v.hears) {
      v.purpose = purpose;
      closeMicrophone(v);
      // Once an AirPods press was used (#5003), it rests for the next press even
      // with 🎧 off; Off in 🎤's menu or 🎧 ends it then.
      if (!v.reads && !v.pressed) { off(''); return; }
      setMode('idle');
      showStatus('');
      return;
    }
    v.openMs = opens ? Math.min(v.idleMs, AFTER_REPLY_MS) : v.idleMs;
    if (purpose !== 'question' && !once && !opens) purpose = 'wake';
    v.purpose = purpose;
    dropEarly(v, 'not sent: listening started over');
    // The night starts or ends while it waits: it looks again then.
    clearTimeout(v.nightTimer);
    v.followUp = opens;
    var night = (opens || purpose === 'wake') && quietHours();
    if (night) {
      var quiet = quietNow(night);
      v.nightTimer = setTimeout(function () {
        if (voice === v && quiet && v.idled && v.mode === 'resting' &&
            document.querySelector('[data-family-talk]') && conversation && conversation.start()) return;
        if (voice === v && v.followUp && v.mode === 'listening' && quietNight()) return listen('wake');
        if (voice === v && v.purpose === 'wake' && (quiet ? v.mode === 'resting' && v.idled
          : v.mode === 'waiting')) listen('wake');
      }, untilMinute(night[quiet ? 1 : 0]) + (opens ? 50 : 1000));
      if (quiet) {
        var label = QUIET_LINE[v.always || 'en'].replace('{to}', night[2]);
        rest(document.querySelector('[data-family-talk]') ? label.replace('🎤', '🎧') : label, true);
        return;
      }
    }
    v.phrases = interrupted ? [interrupted] : [];
    // The phrase being heard keeps a clock of its own (#4360): words said over a
    // reading bring theirs, and nothing carries a sent phrase's clock to the next.
    v.clock = interrupted ? interruptedClock || null : null;
    v.unheardWords = false;
    v.doubts = interrupted ? v.interruptedDoubts || [] : [];
    v.woke = false;
    v.wordsAt = Date.now();
    // Words held for the rest (#3934) were beeped as they came back: not again at
    // their send (#4901 helper checks).
    if (!interrupted || interrupted !== v.toned) v.toned = '';
    v.base = v.input.value.replace(/\s+$/, '');
    v.quickEnds = 0;
    if (!v.captureReady) openMicrophone(v);
    if (purpose === 'wake') {
      // Any end with no beep of its own, such as a question box that went away (#5628).
      if (wasListening && !v.endTold) soundMic(v, 330, 'listening ended');
      setMode('waiting');
      showStatus(waitingLine());
      run(v);
      return;
    }
    v.due = false;
    v.again = 0;
    v.endTold = false;
    setMode('listening');
    showStatus(purpose === 'question' ? 'Listening for your answer…' : 'Listening…');
    var started = 'listening started: ' + (opens ? 'After replies' : once || '🎤 tapped');
    // The stream beeped already when it heard the name (#4539).
    var opening = !v.capture && v.captureReady;
    if (!opening) {
      if (!beeped) soundMic(v, 880, started);
      idle(v);
    }
    if (interrupted) v.hearing = false;
    run(v);
    // Opened just now (#5628): the beep and the silence count from when it records,
    // since a headset takes a moment to switch.
    if (opening) opening.then(function () {
      if (current() !== v || v.mode !== 'listening' || v.captureReady !== opening || !v.capture) return;
      soundMic(v, 880, started);
      idle(v);
    });
    // Words said over the reading are sent like any heard, unless more follow.
    if (interrupted) {
      show(v);
      var wait = v.heldFor === interrupted ? HOST_MORE_MS : HOST_SEND_AFTER_MS;
      if (!v.hearing) v.sendTimer = setTimeout(function () { sendWhenReady(v); }, wait);
    }
  }

  // Gives up once no words have come for `v.openMs`; words heard start it again.
  // It then waits for "Hey Jarvis" with the microphone kept open, by the owner's
  // decision on #3424; a question box rests, but waits for the name in After replies
  // (#5628).
  function idle(v) {
    clearTimeout(v.giveUpTimer);
    function giveUp() {
      if (voice !== v || v.mode !== 'listening') return;
      // Words waiting to be sent, or a phrase the host is still hearing, go first.
      if (heard(v) || v.hearing) { v.giveUpTimer = setTimeout(giveUp, SEND_AFTER_MS); return; }
      soundMic(v, 330, 'no words: listening ended');
      if (v.purpose !== 'question') { listen('wake'); return; }
      if (afterReplies(v)) {
        if (v.question) v.question.tapped = false;
        listen('question');
        return;
      }
      stopListening(v);
      rest(TAP_TO_ANSWER, true);
    }
    v.giveUpTimer = setTimeout(giveUp, v.openMs);
  }

  function run(v) {
    var rec = new HostRecognition(v);
    // A listener let go of mid-phrase never ends: its phrase is not this one's.
    v.hearing = false;
    rec.unasked = v.purpose === 'wake' || v.followUp;
    v.rec = rec;
    v.startedAt = Date.now();
    rec.onresult = function (event) {
      if (current() !== v || v.rec !== rec) return;
      v.quickEnds = 0;
      var said = { text: event.results[0][0].transcript.trim(), doubts: event.results[0].doubts };
      // Already listening, the name called again is not words: it goes on listening.
      if (v.purpose !== 'wake') {
        said = cutCalls(said.text, said.doubts, 0, true);
        if (!said.text) { sayAgain(v, rec); return; }
      }
      idle(v);
      addPhrase(v, said.text, said.doubts);
      if (event.results[0].woke) v.woke = true;
      // Unheard as the words came back: the fast agent, asked now (#3765), may see the
      // turn end before they are sent, and they still say so (#3520).
      if (unheardNow(v)) v.unheardWords = true;
      // More words joined the phrase: the fast agent's answer so far is not its.
      if (v.early && v.early.text !== heard(v)) dropEarly(v, 'not sent: more words followed');
      v.clock = { end: rec.endedAt || Date.now(), words: Date.now(), stt: event.results[0].stt,
        early: event.results[0].early };
      v.hearing = false;
      show(v);
      clearTimeout(v.sendTimer);
      clearTimeout(v.holdTimer);
      v.wordsAt = Date.now();
      heardTone(v);
      if (heard(v)) v.sendTimer = setTimeout(function () { sendWhenReady(v); }, HOST_SEND_AFTER_MS);
    };
    // Speech starting again holds back the send. Noise must not hold it for good
    // (#3449): a phrase that ends with no words lets it go (`onend`), and one still
    // going after HOST_HOLD_CHECK_MS is checked for words.
    rec.onspeechstart = function () {
      if (current() !== v || v.rec !== rec) return;
      v.hearing = true;
      v.noiseOnly = false;
      clearTimeout(v.sendTimer);
      clearTimeout(v.holdTimer);
      if (!heard(v)) return;
      v.holdTimer = setTimeout(function () {
        if (current() !== v || v.rec !== rec || !v.hearing) return;
        rec.probe(function (words) {
          if (current() !== v || v.rec !== rec || !v.hearing || words) return;
          // Only sound: the fast agent's answer sends the words through it (#4541).
          v.noiseOnly = true;
          // Words held for the rest keep their six seconds (#3934 review).
          var left = v.heldFor === heard(v) ? v.wordsAt + HOST_MORE_MS - Date.now() : 0;
          if (left > 0) v.sendTimer = setTimeout(function () { finish(v); }, left);
          else finish(v);
        });
      }, HOST_HOLD_CHECK_MS);
    };
    rec.onerror = function (event) {
      if (current() !== v || v.rec !== rec) return;
      if (event.error === 'host-failed') { v.failed = UNREACHABLE; return; }
      // Hidden, a stalled microphone is the browser refusing to listen in the
      // background: our own aborts never get here, because they let go of `v.rec`.
      if (document.hidden) v.failed = 'background';
    };
    // Each listener ends after one phrase; listening goes on until sent.
    rec.onend = function () {
      if (current() !== v || v.rec !== rec) return;
      v.rec = null;
      v.hearing = false;
      var why = v.failed;
      v.failed = null;
      // A question box waited for this phrase (#5165): `askQuestions` sends its words
      // to the chat at once, then asks the box.
      var box = v.boxWaits;
      v.boxWaits = false;
      if (why === 'background') { background(v, 'listen'); return; }
      if (why) { off(why); return; }
      if (box && questionForm()) { askWaitingBox(v, box); return; }
      if (!listeningMode(v)) return;
      // Tapped done (#3787): what the phrase brought goes at once, and with nothing
      // it goes back to waiting for "Hey Jarvis".
      var tapped = v.doneTap;
      v.doneTap = false;
      // A phrase that held the send back and brought no words (a cough, a fan, a
      // dropped "Thank you.") lets it go when it was due: a second after the last
      // words, not after the noise, or a run of coughs would put it off for good.
      // Already due, it goes now: `run` below replays sound kept while this phrase
      // was transcribed, and the next cough in it would cancel a timer.
      clearTimeout(v.holdTimer);
      if (heard(v)) {
        clearTimeout(v.sendTimer);
        // The detector heard "Hey Jarvis" (#3793): it answers at once. Waiting a
        // second for more words gained nothing, since a waiting phrase without the
        // name is let go of, and made the beep come late.
        var now = tapped || (v.woke && v.purpose === 'wake');
        // Words held for the rest (#3934) keep their longer wait through a cough.
        var wait = v.heldFor === heard(v) ? HOST_MORE_MS : HOST_SEND_AFTER_MS;
        var due = now ? 0 : v.wordsAt + wait - Date.now();
        if (now) finish(v, tapped ? 'tap' : true);
        else if (due > 0) v.sendTimer = setTimeout(function () { sendWhenReady(v); }, due);
        else sendWhenReady(v);
        // Sent, the phrase is with the fast agent: no listener may write a later
        // phrase into the draft it is sent from (#3514). One its answer started
        // already listens.
        if (!listeningMode(v) || v.rec) return;
      }
      // Tapped done stops listening at once (#4201): no next listener here, so the
      // sound after the tap is never heard; `listen` waits for the name with 🎧 on
      // and turns 🎤 off with 🎧 off.
      if (tapped) {
        listen(v.question ? 'question' : working() ? 'turn' : 'answer');
        return;
      }
      var quick = Date.now() - v.startedAt + (rec.replayedMs || 0) < QUICK_END_MS;
      if (rec.heardSound || heard(v) || !(quick || rec.stalled)) {
        v.quickEnds = 0;
        // A listener that ran its time unstalled: background stops are behind it (#4904).
        v.appRetries = 0;
      } else {
        v.quickEnds += 1;
        if (v.quickEnds > QUICK_ENDS_ALLOWED) {
          if (document.hidden) background(v, 'listen');
          else rest('Listening stopped · tap 🎤');
          return;
        }
      }
      run(v);
      // Nothing heard in the sound kept while this phrase was transcribed: the fast
      // agent is asked now, not when the words are sent (#3765).
      if (v.rec && !v.hearing) askEarly(v);
    };
    try {
      rec.start();
    } catch (e) {
      v.rec = null;
      if (document.hidden) background(v, 'listen');
      else rest('Could not start listening');
    }
  }

  function show(v) {
    if (v.purpose === 'wake') return;
    var text = heard(v);
    if (v.purpose === 'question') {
      showStatus(text ? 'Heard: ' + text : 'Listening for your answer…');
      return;
    }
    var value = text ? v.base + (v.base ? ' ' : '') + text : v.base;
    if (v.input.value !== value) {
      v.input.value = value;
      v.written = value;
      v.input.dispatchEvent(new Event('input', { bubbles: true }));
    }
  }

  // Typing while it listens keeps what was typed: the draft so far becomes the new
  // start, the words already heard stay in it, and nothing is sent until speech
  // starts again.
  document.addEventListener('input', function (event) {
    var v = voice;
    if (!v || event.target !== v.input || v.mode !== 'listening') return;
    // Only the person's own typing: the composer clearing itself after a send, and
    // this script's own writes, are not edits to keep.
    if (!event.isTrusted || v.input.value === v.written) return;
    v.base = v.input.value.replace(/\s+$/, '');
    v.written = v.input.value;
    v.phrases = [];
    v.toned = '';
    v.doubts = [];
    v.unheardWords = false;
    dropEarly(v, 'not sent: typed over');
    clearTimeout(v.sendTimer);
    v.sendTimer = null;
  }, true);

  // Sound held for a next listener (`carry`) is words for the chat and question it was
  // said in (#5161 review): dropped when either changes, and with `stop` it is not held
  // any more either (a rest, a tap that ends the message).
  function dropHeld(v, stop) {
    if (!v.capture) return;
    v.capture.carry = [];
    if (stop) v.capture.keep = false;
  }

  function stopListening(v) {
    // The phrase a question box waited for is let go of (#5165); the box is asked
    // when voice mode next looks for one (a tap on 🎤 or 🎧, the box's next swap).
    v.boxWaits = false;
    // Words waiting for the fast agent (#4541) go now, as they did at the second.
    var waiting = v.waitingFor;
    v.waitingFor = null;
    if (waiting && v.early === waiting && listeningMode(v) && heard(v)) finish(v, true);
    clearTimers(v);
    var rec = v.rec;
    v.rec = null;
    if (rec) {
      try { rec.abort(); } catch (e) { /* already ended */ }
    }
    if (listeningMode(v)) setMode('idle');
  }

  // After replies (#5628): Jarvis that also listens for a short while once the agent has
  // spoken. It is picked with 🎧 on only, as it needs something read aloud.
  function afterReplies(v) { return v.hears && v.after; }

  // Listening for a message or an answer, or waiting for "Hey Jarvis".
  function listeningMode(v) {
    return v.mode === 'listening' || v.mode === 'waiting';
  }

  // `idled`: it rests because no words came, so a 🔊 note is still read (#3456).
  function rest(text, idled) {
    var v = voice;
    if (!v) return;
    v.idled = !!idled;
    if (v.mode === 'listening') soundMic(v, 330, 'listening ended: ' + text);
    // Any other rest ends a wait to start again (#4904); `background` sets it after.
    v.appRetrying = false;
    clearTimeout(v.appRetryTimer);
    stopListening(v);
    // Sound held for a next listener goes too: a later tap must not send it (#5161).
    dropHeld(v, true);
    // 🎤 off, as after an AirPods press (#5003): a listener that stalled or would not
    // start lets go of the microphone too, so the AirPods leave call mode.
    if (!v.hears) closeMicrophone(v);
    setMode('resting');
    showStatus(text);
  }

  // The browser will not `what` ('listen' or 'speak') with the page hidden: pause
  // as before, say which, and do not try it hidden again while voice mode stays on.
  // A reply cut off before it was read stays unread for the tap that resumes.
  function background(v, what) {
    if (voice !== v) return;
    // Frozen while resting in the app with headphones (idled, a tap's pause, a wait
    // to start again) or while waiting for headphones: nothing was running, so that
    // rest stands with its own timers and resume (#4904).
    if (what === 'frozen' && v.mode === 'resting' &&
        (appHeadphones() || v.appRetrying || v.headphonesPaused)) return;
    var again = what !== 'headphones' && appHeadphones() &&
      (v.mode !== 'resting' || v.appRetrying);
    if (what !== 'frozen' && what !== 'headphones' && !again) v.blocked[what] = true;
    // After replies (#5628): the listening this cut off, or kept from starting, is
    // still owed when voice mode goes on: at once where it had started, also while a
    // new turn runs; not where words said in it are being sent.
    if (v.mode === 'listening' && !v.endTold && !v.waitingFor) v.due = 'now';
    else if (what === 'listen') v.due = v.due || 'ended';
    if (v.reading) {
      // The reply cut off is read again first, in turn with what landed meanwhile.
      var cut = v.readFrom !== null && v.spokenId;
      v.spokenId = v.reading.before;
      if (v.reading.note) v.noted = false;
      markReadEnd(v);
      if (cut) v.landedReading[cut] = true;
    }
    v.reading = null;
    stopSpeaking(v);
    // No headphones in the app's background: the microphone itself is let go of, not
    // only the listener, so it cannot move to the phone's own (#4860).
    // Headphones coming back resume it by themselves, unless this browser has
    // already refused to listen or read hidden this session: that waits for a tap.
    v.headphonesPaused = what === 'headphones' && !v.blocked.listen && !v.blocked.speak;
    if (what === 'headphones') closeMicrophone(v);
    if (!again) { rest(BACKGROUND[what]); return; }
    // In the app with headphones: never left paused (#4904). Headphones going
    // meanwhile turn this into their own pause, which their return resumes.
    v.appRetries = (v.appRetries || 0) + 1;
    console.log('agentdeck-voice-retry:' + what + ':' + v.appRetries);
    rest(APP_RETRYING);
    v.headphonesPaused = true;
    v.appRetrying = true;
    var wait = what === 'frozen' ? 0 :
      Math.min(APP_RETRY_MS * Math.pow(2, v.appRetries - 1), APP_RETRY_MAX_MS);
    clearTimeout(v.appRetryTimer);
    v.appRetryTimer = setTimeout(function () {
      if (voice === v && v.appRetrying && v.mode === 'resting' && appAllowsVoice()) {
        resumeFromPause(v);
      }
    }, wait);
  }

  // A tap after a pause: what arrived meanwhile and was not read first — the
  // reply, or while the agent still works its 🔊 note — then on.
  function resume(v) {
    if (v.question) { askNext(v); return; }
    var reply = lastReply();
    var unread = reply && reply.id !== v.spokenId;
    if (unread && !working()) {
      v.replyDeadline = 0;
      speakReply(v);
      return;
    }
    if (unread && !v.noted) {
      setMode('idle');
      speakNote(v);
      if (v.mode === 'speaking') return;
    }
    listen(working() ? 'turn' : 'answer');
  }

  function restoreDraft(v) {
    if (v.input.value !== v.base) {
      v.input.value = v.base;
      v.input.dispatchEvent(new Event('input', { bubbles: true }));
    }
  }

  // The words are due: ones Whisper itself ends with "…" wait HOST_MORE_MS more in
  // quiet (#3934), still listening, so the rest joins the same message; others go
  // now. The fast agent's MORE is taken in `finish`, once it answers.
  function sendWhenReady(v) {
    if (voice !== v || !listeningMode(v)) return;
    var text = heard(v);
    if (!text || v.heldFor === text || !TRAILS_OFF.test(text) ||
        !relayed(v, words(text).join(' '))) {
      finish(v);
      return;
    }
    v.heldFor = text;
    showStatus('Listening for the rest…');
    v.sendTimer = setTimeout(function () { finish(v); }, HOST_MORE_MS);
  }

  // A second after the words: act on what was heard. Words for the chat wait, still
  // listening, until the fast agent answers (#4541); `atOnce` (a tap, `'tap'`, or "Alexa,
  // <message>" in one breath) stops listening and waits for it as before.
  function finish(v, atOnce) {
    if (voice !== v || !listeningMode(v)) return;
    // A question box waits for the phrase being heard (#5165): it sends all the
    // words at once when that phrase is back.
    if (v.boxWaits && !atOnce) return;
    var text = heard(v);
    if (!text) return;
    if (!atOnce && untilAnswered(v, text)) return;
    var held = v.heldFor === text;
    v.heldFor = '';
    var said = words(text).join(' ');
    v.phrases = [];
    var unheardWords = v.unheardWords;
    v.unheardWords = false;
    clearTimeout(v.sendTimer);
    // The fast agent asked early for these very words, with no 🔊 line read since.
    var early = v.early;
    v.early = null;
    if (early && (early.text !== text || early.aloud !== v.aloudSeq || !relayed(v, said))) {
      v.early = early;
      dropEarly(v, 'not sent: the words changed');
      early = null;
    }
    var doubts = v.doubts || [];
    v.doubts = [];
    // Its own reading heard back is never sent (#4368).
    if (echoOfReading(v, text)) {
      logDropped(v, text, 'its own reading heard back');
      if (early) { v.early = early; dropEarly(v, 'not sent: its own reading heard back'); }
      restoreDraft(v);
      return;
    }
    if (v.purpose === 'wake') { woken(v, text, doubts); return; }
    var marked = markUnsure(text, doubts);
    if (v.purpose === 'question') { answerQuestion(v, text, doubts.length > 0); return; }
    if (ROOM_PHRASE.test(said)) {
      logDropped(v, text, 'a command: only after the name');
      restoreDraft(v);
      speak(ownLine('room'), function () { listen(working() ? 'turn' : 'answer'); });
      return;
    }
    if (said === 'cancel') {
      logDropped(v, text, 'a command: cancel');
      restoreDraft(v);
      soundMic(v, 880, 'cancelled, listening on');
      showStatus('Cancelled · listening…');
      return;
    }
    if (said === 'stop' && working()) {
      logDropped(v, text, 'a command: stop');
      restoreDraft(v);
      // The side chat has no Stop of its own here (#4349): the main chat's is not
      // pressed for it, and "stop" is not sent to it either.
      if (onSide(v)) {
        soundMic(v, 880, 'stop not taken here, listening on');
        showStatus('Stop works only in the main chat · listening…');
        return;
      }
      var stop = document.querySelector('#composer-controls .stop-button');
      var interrupt = document.getElementById('interrupt-form');
      if (stop) stop.click();
      else if (interrupt) interrupt.requestSubmit();
      tone(440);
      showStatus('Stopping the turn…');
      return;
    }
    var send = v.form.querySelector('#composer-controls button[type="submit"]:not(.stop-button)');
    if (!send || send.disabled) {
      logDropped(v, text, 'the Send button was off');
      // Said aloud too (#4825): someone away from the screen hears it was not sent.
      speak(ownLine('notSent'), function () {
        listen(working() ? 'turn' : 'answer');
        showStatus('Could not send · on screen');
      });
      showStatus('Could not send · on screen');
      return;
    }
    // Beeped as they came back (#4901), and not again at the send; others beep there.
    var toned = v.toned === text;
    showStatus('Heard · passing it on…');
    // One phrase at a time: listening waits for the fast agent's answer, so no
    // later phrase is written into the draft this one is sent from.
    var base = v.base;
    var shown = v.input.value;
    stopListening(v);
    // Words said while the fast agent answers ("Hey Jarvis, <message>" stops listening
    // for it) wait for the next listener, as they do while a phrase is heard (#5161
    // review). Not after a tap on 🎤 or an AirPods press: no sound after it is kept.
    if (v.capture && atOnce !== 'tap') v.capture.keep = true;
    v.relaying = true;
    var asked = early ? early.at : Date.now();
    // Names this phrase in the voice log, so what the page really sent is saved
    // beside what the fast agent proposed (#3475).
    var id = early ? early.id : phraseId(asked);
    if (early) v.aloud.splice(0);
    var clock = v.clock;
    v.clock = null;
    // `sent` is when the second after the words was over, not when the fast agent
    // answered (#4541): the voice log splits the wait from the fast agent's time.
    if (clock) { clock.id = id; clock.sent = clock.due || Date.now(); }
    v.relayPurpose = working() ? 'turn' : 'answer';
    var relayTarget = v.target;
    // What the person had not heard when they stopped speaking (#3520).
    var unheard = unheardNow(v) || unheardWords;
    var last = v.lastAloud;
    var cutHeard = v.cutReading ? v.cutHeard : null;
    var ask = early || startAsk(v, text, id, false, marked);
    // Clear words go now, as heard; the ask runs on for the voice log (#4924).
    var clear = !atOnce && !ask.done && clearWords(v, text, doubts);
    var then = function (answer) {
      v.relaying = false;
      if (current() !== v) return;
      // A question box asked while the fast agent answered (🎧 off, or its reading
      // over) left its listen for this wait (#5161): it is the box's answer that is
      // listened for then. Only a reading still playing (`v.speaking`) listens at its
      // own end: a reading that ended meanwhile leaves the mode at 'speaking', as its
      // listen waited for this one.
      var after = function () {
        if (v.speaking) return;
        if (v.question) {
          if (v.relayPurpose === 'question') listen('question');
          return;
        }
        listen(working() ? 'turn' : (v.relayPurpose || 'answer'));
      };
      // Not sent, and it no longer listens: the low beep says so (#5628), or the
      // "heard" beep would be the last the person hears of it.
      var notSent = function (why) {
        after();
        if (current() !== v || v.question) return;
        if (v.mode !== 'listening' && v.mode !== 'speaking') soundMic(v, 330, 'not sent: ' + why);
      };
      if (answer && answer.jump) {
        // The way back to the deck chat (#3816): the words go nowhere, the page goes there.
        v.input.value = v.input.value === shown ? base : v.input.value;
        v.input.dispatchEvent(new Event('input', { bubbles: true }));
        reportSent(v, id, null, 'not sent: back to the deck chat');
        showStatus('Back to the deck chat…');
        var back = answer.jump;
        v.jump = { title: back.title, go: function () { goTo(back.path); } };
        jumpNow(v);
        return;
      }
      if (v.target !== relayTarget) {
        // The switch moved to the other chat meanwhile (#4349): the box now holds
        // that chat's draft, and the words were meant for the one left.
        showStatus('Not sent · switched chats');
        reportSent(v, id, null, 'not sent: switched chats');
        notSent('switched chats');
        return;
      }
      if (answer && answer.relay === null) {
        // Plain noise: nothing is sent and nothing said; the draft is what it was
        // with anything typed meanwhile.
        v.input.value = v.input.value === shown ? base : v.input.value;
        v.input.dispatchEvent(new Event('input', { bubbles: true }));
        showStatus('Not sent · listening…');
        reportSent(v, id, null, 'not sent: taken as noise');
        // After replies listens once more, so noise does not use up the owner's turn to
        // speak, and talk in the room cannot keep it going either (#5628).
        if (v.noiseAgain && !working()) { v.noiseAgain = false; v.due = 'ended'; }
        notSent('taken as noise');
        return;
      }
      // Not over a reading or a question box that came meanwhile: those take the
      // ordinary send (#3934 review).
      var holding = v.mode !== 'speaking' && !v.question && v.relayPurpose !== 'question';
      if (answer && answer.more && !held && holding && (v.sentAt || 0) < asked &&
          v.input.value === shown) {
        // Stopped mid-thought (#3934): not sent. Listening starts over with the words
        // kept, as words said over a reading are, and they wait HOST_MORE_MS of quiet
        // for the rest; the next ask is for all of it.
        v.input.value = base;
        v.input.dispatchEvent(new Event('input', { bubbles: true }));
        reportSent(v, id, null, 'not sent: held for the rest');
        v.heldFor = text;
        v.interrupted = text;
        v.interruptedDoubts = doubts;
        v.interruptedClock = clock;
        // Once, so Hey Jarvis mode listens for the rest rather than for the name.
        v.once = 'the rest of the sentence';
        listen(working() ? 'turn' : (v.relayPurpose || 'answer'));
        if (current() === v && v.heldFor === text) {
          v.unheardWords = unheard;
          showStatus('Listening for the rest…');
        }
        return;
      }
      if ((v.sentAt || 0) >= asked) {
        // Sent by hand meanwhile: that send carried the draft, so this one would
        // send it twice. The hand send wins (the owner's decision on #3448).
        showStatus('Sent · listening…');
        reportSent(v, id, null, 'not sent: sent by hand meanwhile');
        after();
        return;
      }
      var words = answer ? answer.relay : marked;
      // What was typed meanwhile is kept: after the words, or, edited into them,
      // in place of them.
      var now = v.input.value;
      var value = base + (base ? ' ' : '') + words;
      if (now !== shown) value = now.indexOf(shown) === 0 ? value + now.slice(shown.length) : now;
      v.input.value = value;
      v.input.dispatchEvent(new Event('input', { bubbles: true }));
      var button = v.form.querySelector(
        '#composer-controls button[type="submit"]:not(.stop-button)');
      if (!button || button.disabled) {
        showStatus('Could not send · on screen');
        reportSent(v, id, null, 'not sent: could not send, left on screen');
        // Said aloud as when Send was off at once (#4825 review): Send went off
        // while the fast agent answered, and someone away from the screen hears it.
        // A question box speaks for itself, and a reading playing is not cut off for
        // it (as `after`); the status and the voice log still say it.
        if (v.question) { after(); return; }
        if (v.speaking) return;
        speak(ownLine('notSent'), function () {
          listen(working() ? 'turn' : (v.relayPurpose || 'answer'));
          showStatus('Could not send · on screen');
        });
        return;
      }
      // Its own line is said only if the chat stays silent (#3799).
      v.fastSay = answer && answer.say ? { text: answer.say, id: id } : null;
      v.spoken = { unheard: unheard, last: last, cut: cutHeard, at: Date.now() };
      // Its answer is timed from here (#4360). Each sent phrase keeps its own clock,
      // so a second one sent while the first waits does not take over its answer.
      if (clock && clock.id === id) answerPressed(v, clock, relayTarget, value);
      if (!toned) soundMic(v, 660, 'words sent');
      button.click();
      v.fastSay = null;
      reportSent(v, id, value, answer ? 'sent' : clear ? 'sent as heard: clear words'
        : 'sent as heard: no answer in time', relayTarget === 'side' ? sideKey() : '');
      v.base = '';
      showStatus(working() ? 'Sent as a follow-up · listening…' : 'Sent');
      after();
    };
    if (!clear) { answered(ask, then); return; }
    then(null);
    // The fast agent's line, when it comes, is still what a quiet chat says for
    // this send (#3799), as when it answered in time.
    var quiet = v.quiet;
    answered(ask, function (answer) {
      if (answer && answer.say && quiet && v.quiet === quiet && !quiet.fallbackId) {
        quiet.fallback = answer.say;
        quiet.fallbackId = id;
      }
    });
  }

  function phraseId(at) {
    return at.toString(36) + Math.random().toString(36).slice(2, 8);
  }

  // Whether a phrase whose words are `said` goes to the chat through the fast agent,
  // rather than being a command of voice mode's own.
  function relayed(v, said) {
    if (v.purpose !== 'answer' && v.purpose !== 'turn') return false;
    return !ROOM_PHRASE.test(said) && said !== 'cancel' && !(said === 'stop' && working());
  }

  // The "heard" beep as soon as a message's words come back (#4901), not once the
  // fast agent has answered about 2 s later: in a pocket it is how the person knows
  // they were heard. `finish` does not beep again for the same words; words that
  // join them beep when they come back. Ones that trail off wait for the rest first.
  function heardTone(v) {
    var text = heard(v);
    if (!text || v.toned === text || v.mode !== 'listening' || TRAILS_OFF.test(text) ||
        !relayed(v, words(text).join(' ')) || echoOfReading(v, text)) return;
    // A Send that is off says "not sent" instead: no "heard" before it.
    var send = v.form.querySelector('#composer-controls button[type="submit"]:not(.stop-button)');
    if (!send || send.disabled) return;
    v.toned = text;
    soundMic(v, 660, 'words heard');
  }

  // The fast agent asked as soon as the words come back (#3765), with the send still
  // a second away: `finish` takes its answer when the words are still the same.
  // The 🔊 lines it is told stay for the next ask until then.
  function askEarly(v) {
    if (voice !== v || v.relaying || v.mode !== 'listening') return;
    var text = heard(v);
    if (!text || (v.early && v.early.text === text)) return;
    dropEarly(v, 'not sent: more words followed');
    if (!relayed(v, words(text).join(' '))) return;
    askFor(v, text);
  }

  // The ask `finish` takes when the words are still `text`; the 🔊 lines it is told
  // stay for the next ask until then.
  function askFor(v, text) {
    var ask = startAsk(v, text, phraseId(Date.now()), true, markUnsure(text, v.doubts));
    v.early = ask;
    return ask;
  }

  // Words for the chat are sent when the fast agent answers, not when the second
  // after them is over (#4541): listening goes on meanwhile, so more words join the
  // phrase (`onresult` drops this ask, and the next listener asks again). True while
  // it waits. The ask times out at FAST_WAIT_MS, and then the words go as heard.
  function untilAnswered(v, text) {
    if (v.mode !== 'listening' || v.relaying || !relayed(v, words(text).join(' ')) ||
        echoOfReading(v, text)) return false;
    var ask = v.early;
    if (!ask || ask.text !== text || ask.aloud !== v.aloudSeq) {
      // No ask yet (sound went on as the words came back), or one for other words.
      if (ask) dropEarly(v, 'not sent: the words changed');
      ask = askFor(v, text);
    }
    if (v.clock && !v.clock.due) v.clock.due = Date.now();
    if (ask.done || clearWords(v, text, v.doubts)) return false;
    // Listening stopped meanwhile (`stopListening`: a hidden page, a rest) sends
    // the words at once rather than leave them in the draft.
    v.waitingFor = ask;
    answered(ask, function () {
      // Sound still going holds the send until its words come back or the check
      // finds none (`noiseOnly`, #3449); words that joined dropped this ask.
      if (voice !== v || v.early !== ask || (v.hearing && !v.noiseOnly)) return;
      finish(v);
    });
    return true;
  }

  // Words that go as heard, without waiting for the fast agent (#4924, the owner's
  // pick; `[speech] skip_helper_when_clear`, only with Whisper, whose doubt scores say
  // what is clear): its 2.1 s a phrase was most of the wait before the chat had the
  // message. Not words Whisper doubted, ones that trail off, or what may be an ask
  // to go back, which the fast agent has to see before anything is sent. It is still
  // asked, so the voice log keeps it, but its answer comes too late to fix the words,
  // drop them as noise or hold them for the rest of a thought.
  // The fast agent takes an ask to go back "in any words or language" (`BACK_RULE`),
  // so this is wide on purpose: any word that names a chat, the deck (AgentDeck too)
  // or a move waits for it, at worst the 2 s it takes (#4924 review).
  var BACK_ASK = /deck|dekki|\bdick|chat|chätt|keskustelu|takaisin|\bback\b|\bpala|\bgo to\b|\bswitch|\bopen\b|\bmene|\bsiirr|\bavaa/i;
  function clearWords(v, text, doubts) {
    return !!v.skipClear && !(doubts && doubts.length) && !TRAILS_OFF.test(text) &&
      !BACK_ASK.test(text);
  }

  // An early answer not taken: the voice log says why, and the next ask tells the
  // fast agent to forget it.
  function dropEarly(v, why) {
    var early = v.early;
    if (!early) return;
    v.early = null;
    v.dropped = early.id;
    reportSent(v, early.id, null, why);
  }

  // Asks the fast agent about `text` (#3444); `answered` hears its answer. `keep`
  // leaves the 🔊 lines it is told for the next ask. `marked` is `text` as the fast
  // agent is told it, its doubted parts marked (#3817).
  function startAsk(v, text, id, keep, marked) {
    var ask = { text: text, id: id, at: Date.now(), aloud: v.aloudSeq, done: false,
      answer: null, waiting: [] };
    var aloud = keep ? v.aloud.slice() : v.aloud.splice(0);
    var drop = v.dropped || '';
    v.dropped = '';
    var timer = setTimeout(function () { finished(null); }, FAST_WAIT_MS);
    function finished(answer) {
      if (ask.done) return;
      ask.done = true;
      ask.answer = answer;
      clearTimeout(timer);
      ask.waiting.splice(0).forEach(function (then) { then(answer); });
    }
    fetch('/api/voice/heard', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_key: v.key, text: marked || text, aloud: aloud, id: id,
        run: v.run, drop: drop })
    }).then(function (reply) { return reply.ok ? reply.json() : null; })
      .then(function (body) {
        if (!body || (typeof body.relay !== 'string' && body.relay !== null)) {
          finished(null);
          return;
        }
        var relay = body.relay === null ? null : body.relay.trim() || marked || text;
        var jump = body.jump && typeof body.jump.path === 'string' ? body.jump : null;
        finished({ say: speakable(String(body.say || '')), relay: relay, jump: jump,
          more: body.more === true });
      }, function () { finished(null); });
    return ask;
  }

  // The fast agent's answer to an ask: `{say, relay}`, relay null for noise; or null
  // when it has none in time.
  function answered(ask, then) {
    if (ask.done) { then(ask.answer); return; }
    ask.waiting.push(then);
  }

  // ---- how long a phrase waited (#3765) -------------------------------------

  // A sent phrase's answer is timed (#4360) by a clock of its own, kept in
  // `v.answerClocks` until it is reported or given up on: `pressed`, the chat it went
  // to, the start of its words, and the last transcript line on the page then.
  function answerPressed(v, clock, target, value) {
    clock.pressed = Date.now();
    clock.target = target;
    clock.head = spaced(value).slice(0, 40);
    clock.seq = lastSeq(chatLog(target));
    answerClocks(v).push(clock);
  }

  function answerClocks(v) {
    var now = Date.now();
    // An answer not on the page within VOICE_TIMED_MS of the press, or not read
    // within it of arriving, was a long piece of work's, not the phrase's.
    v.answerClocks = (v.answerClocks || []).filter(function (clock) {
      return !clock.reported && now - (clock.shown || clock.pressed) <= VOICE_TIMED_MS;
    });
    return v.answerClocks;
  }

  function spaced(text) {
    return String(text || '').trim().split(/\s+/).join(' ');
  }

  function chatLog(target) {
    return document.querySelector(target === 'side' ? '[data-side-view-log]' : '.transcript');
  }

  function lastSeq(log) {
    var last = -1;
    if (!log) return last;
    log.querySelectorAll('[data-event-seq]').forEach(function (el) {
      var seq = parseInt(el.getAttribute('data-event-seq'), 10);
      if (seq > last) last = seq;
    });
    return last;
  }

  // One rule binds each sent phrase to its own turn, here and in the deck's
  // `voice_helper.phrase_turns` (#4360): phrases in the order they were pressed take
  // the chat's lines in transcript order, each line one phrase's at most. A phrase's
  // line is the first newer than its press, and than every earlier phrase's line,
  // with its words; a line only queued behind a busy turn (`data-queued`) is not the
  // agent taking it, and a send still pending is not in the transcript yet. Its
  // answer is the chat's first words after that line. So the same question asked
  // twice before the first one shows binds the second to the second line.
  function phraseLine(log, clock) {
    var lines = log.querySelectorAll('.ev.user[data-event-seq]:not(.sub):not([data-queued])');
    for (var i = 0; i < lines.length; i++) {
      var text = lines[i].querySelector('.ev-text');
      if (parseInt(lines[i].getAttribute('data-event-seq'), 10) <= clock.seq) continue;
      if (text && spaced(text.textContent).indexOf(clock.head) >= 0) return lines[i];
    }
    return null;
  }

  function replyAfter(log, seq) {
    var lines = log.querySelectorAll('.ev.assistant[data-event-seq]:not(.sub):not(.failed)');
    for (var i = 0; i < lines.length; i++) {
      var text = lines[i].querySelector('.ev-text');
      if (parseInt(lines[i].getAttribute('data-event-seq'), 10) <= seq) continue;
      if (text && spaced(text.textContent)) return lines[i];
    }
    return null;
  }

  // The chat's transcript changed: a waiting phrase whose answer is now on the page
  // is stamped `shown` now, when it arrived, whether or not it can be read yet.
  function replyArrived(v, target) {
    var log = chatLog(target);
    if (!log) return;
    var clocks = answerClocks(v);
    clocks.forEach(function (clock, i) {
      if (clock.target !== target || !clock.head) return;
      if (clock.lineSeq == null) {
        var line = phraseLine(log, clock);
        if (!line) return;
        clock.lineSeq = parseInt(line.getAttribute('data-event-seq'), 10);
        // That line is this phrase's alone: every phrase pressed later looks past it.
        clocks.slice(i + 1).forEach(function (later) {
          if (later.target === target) later.seq = Math.max(later.seq, clock.lineSeq);
        });
      }
      if (clock.shown) return;
      var reply = replyAfter(log, clock.lineSeq);
      if (!reply) return;
      clock.shown = Date.now();
      clock.replyId = reply.id;
      clock.replySeq = parseInt(reply.getAttribute('data-event-seq'), 10);
      timed(v, clock);
    });
  }

  // `reply` is `clock`'s own answer when it is the answer saved for it or a later
  // line of the same turn: at or after that answer, with no user line of the chat
  // between the phrase's own line and it. A later phrase's answer, read while this
  // phrase's sat on the page unread, is not this phrase's voice (#4360).
  function ownReply(clock, reply) {
    if (clock.replyId && reply.id === clock.replyId) return true;
    var seq = parseInt(reply.getAttribute('data-event-seq'), 10);
    if (isNaN(seq) || isNaN(clock.replySeq) || seq < clock.replySeq) return false;
    var log = chatLog(clock.target);
    if (!log) return false;
    var users = log.querySelectorAll('.ev.user[data-event-seq]:not(.sub):not([data-queued])');
    for (var i = 0; i < users.length; i++) {
      var at = parseInt(users[i].getAttribute('data-event-seq'), 10);
      if (at > clock.lineSeq && at < seq) return false;
    }
    return true;
  }

  // `reply` is about to be read: it is the voice of each answered phrase whose own
  // answer it is. Those phrases go with that one reading (`speak` takes them onto its
  // token), so only its own audio starting stamps them, never another reading of the
  // same words; one stopped before its sound stamps none, and a later reading of the
  // phrase's answer can still. The fast agent's own lines and voice mode's are not the
  // chat's answer and are not timed.
  function replyRead(v, reply) {
    replyArrived(v, v.target);
    v.readClocks = answerClocks(v).filter(function (clock) {
      return clock.shown && !clock.voice && clock.target === v.target && ownReply(clock, reply);
    });
  }

  // A reading's audio starting: the voice of the phrases that reading was for.
  function heardVoice(v, token) {
    (token.clocks || []).forEach(function (clock) {
      if (clock.voice) return;
      clock.voice = Date.now();
      // Its answer is heard while the agent writes it (#4543): the log says so. Set
      // only once a draft's sound starts, and only while its finished line has not
      // landed, so an answer not heard before its line is not counted.
      if (token.draft && !token.draft.rowId) clock.draft = true;
      timed(v, clock);
    });
  }

  // Saved in the voice log once the phrase was sent and the chat's answer reached the
  // page, whether or not it is read aloud (🎤 alone reads nothing, a reply can be cut
  // off): ms from the end of speech to its words (`stt` of them the host's model), the
  // send's decision, the Send press after the fast agent and the answer on the page.
  // Its voice, when it starts later, is saved again with the rest, and the log merges
  // the two whichever lands first (#3765, #4360).
  function timed(v, clock) {
    if (!clock.id || !clock.shown || clock.reported) return;
    if (!clock.voice && clock.shownSaved) return;
    if (clock.voice) clock.reported = true;
    else clock.shownSaved = true;
    var timing = {
      words: clock.words - clock.end, sent: clock.sent - clock.end,
      pressed: clock.pressed - clock.end, shown: clock.shown - clock.end
    };
    if (clock.voice) timing.voice = clock.voice - clock.end;
    // Why its reply was not read as it was written (#4543): voice mode held it.
    if (clock.waited) timing.waited = clock.waited;
    if (typeof clock.stt === 'number') timing.stt = clock.stt;
    if (typeof clock.early === 'string') timing.early = clock.early;
    if (clock.draft) timing.draft = true;
    try {
      fetch('/api/voice/sent', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
        body: JSON.stringify({ session_key: v.key, id: clock.id, timing: timing })
      }).catch(function () { /* only measured */ });
    } catch (e) { /* only measured */ }
  }

  // Starts the fast agent while the phrase is still being transcribed (#3507), so
  // it is not started on the phrase's own time; the server ignores a running one,
  // and one for a spell (`run`) whose end it already had.
  function warmFast(v) {
    if (voice !== v) return;
    try {
      fetch('/api/voice/warm', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ session_key: v.key, run: v.run })
      }).catch(function () { /* the phrase starts it instead */ });
    } catch (e) { /* the phrase starts it instead */ }
  }

  // What the page really did with a phrase, for the voice log (#3475): the text the
  // composer sent, or null and why nothing was. Told when Send is pressed, not when
  // the send lands: a failed send still reads as sent, a limit the owner accepted.
  // `to` names the side chat a send went to (#4349), whose transcript holds its waits.
  function reportSent(v, id, text, how, to) {
    try {
      fetch('/api/voice/sent', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
        body: JSON.stringify({ session_key: v.key, id: id, text: text, how: how, to: to || '' })
      }).catch(function () { /* the log then says it was not reported */ });
    } catch (e) { /* the log then says it was not reported */ }
  }

  // Something in the chat not read aloud: a reply, one cut off by the person talking
  // over it, or a turn not started from here.
  function unheardNow(v) {
    return unreadReply(v) || !!v.cutReading || (working() && !!v.unheardTurn);
  }

  // Only a yes or a no, the words a phantom phrase most often is (#3520).
  var SHORT_ANSWER = ('yes yeah yep yup ya ok okay sure right no nope nah juu joo jep ' +
    'kyllä okei selvä ei go ahead do it please').split(' ');
  function shortAnswer(text) {
    var said = words(text);
    return !!said.length && said.every(function (w) { return SHORT_ANSWER.indexOf(w) >= 0; });
  }

  // A 🔊 line read aloud, for the fast agent's memory.
  function readAloud(v, text) {
    v.aloud.push(text);
    if (v.aloud.length > ALOUD_KEPT) v.aloud.shift();
    v.aloudSeq = (v.aloudSeq || 0) + 1;
  }

  // A 🔊 paragraph read while it is written grows: its one entry grows with it,
  // and `aloudSeq` tells an early ask its 🔊 lines changed. An entry an ask took
  // meanwhile is gone: the words added since are its own entry.
  function draftAloud(v, draft, text) {
    if (text === draft.said) return;
    var at = v.aloud.lastIndexOf(draft.said);
    if (at >= 0) {
      v.aloud[at] = text;
      v.aloudSeq = (v.aloudSeq || 0) + 1;
    } else {
      var rest = restAfter(text, draft.said);
      if (rest) readAloud(v, rest);
    }
    draft.said = text;
  }

  // A phrase heard while waiting: anything without "Hey Jarvis" is let go of; the
  // words after it are a message, as if heard while listening for one. A phrase the
  // detector woke on counts even when Whisper wrote the name some other way: then
  // all of its words are the message.
  function woken(v, text, doubts) {
    var woke = v.woke;
    v.woke = false;
    // Only the name alone listens next; any other way on, an early beep is spent.
    var beeped = v.beeped;
    v.beeped = 0;
    var match = findName(text, woke);
    if (!match && !woke) { logDropped(v, text, 'heard while waiting, without the name'); return; }
    var message = text;
    if (match) {
      var after = afterWake(text, doubts, match);
      message = after.text;
      doubts = after.doubts;
    }
    // The name alone listens at once: the listening beep is its only answer, so no
    // spoken line is there for the microphone to hear (#3781).
    var misheard = v.misheard;
    v.misheard = false;
    if (!message) {
      v.once = 'Jarvis';
      v.beeped = beeped;
      var next = v.question ? 'question' : working() ? 'turn' : 'answer';
      // Sound went on past the name but its words were not a sentence (#4825): it
      // says so, then listens, so a lost sentence is never only a second beep.
      if (misheard) { speak(ownLine('again'), function () { v.once = 'Jarvis'; listen(next); }); return; }
      listen(next);
      return;
    }
    // A question box waiting in Hey Jarvis mode: the words after the name answer it.
    if (v.question) {
      setMode('listening');
      v.purpose = 'question';
      answerQuestion(v, message, doubts.length > 0);
      return;
    }
    v.purpose = working() ? 'turn' : 'answer';
    v.base = v.input.value.replace(/\s+$/, '');
    setMode('listening');
    showStatus('Listening…');
    v.phrases = [message];
    v.doubts = doubts;
    show(v);
    finish(v, true);
  }

  // ---- question boxes -----------------------------------------------------

  function questionForm() {
    // The main chat's question boxes wait while voice mode follows the side chat (#4349).
    if (onSide(voice)) return null;
    return document.querySelector('#pending-interaction form[data-interaction-kind]');
  }

  // The stream re-sends the same question on a reconnect; it is asked once.
  function askQuestions(form) {
    var v = current();
    var id = form.querySelector('input[name="interaction_id"]');
    var key = id ? id.value : form;
    if (!v) return;
    if (v.asked === key) {
      // The same box swapped in again: the answers given so far are carried into
      // it, and the rest go into the one on the page.
      var q = v.question;
      if (q && q.form !== form) {
        carryAnswers(q.form, form);
        q.form = form;
        q.sets = Array.prototype.slice.call(form.querySelectorAll('fieldset'));
      }
      return;
    }
    // Words for the chat said just before the box came are sent, not let go of
    // (#5165). A phrase still being said or transcribed ends there, as at a tap on
    // 🎤, and the box is asked once its words are back (`onend`); the box's own
    // listen waits for their send (`then`).
    var forChat = v.mode === 'listening' && v.purpose !== 'question';
    var rec = forChat && v.rec;
    if (rec && !rec.aborted && (rec.done || rec.cut())) {
      // No earlier send or noise check may stop that listener meanwhile; a tap on
      // 🎤 that brought the box is kept for it.
      clearTimeout(v.sendTimer);
      clearTimeout(v.holdTimer);
      v.boxWaits = v.tapQuestion || v.boxWaits === 'tap' ? 'tap' : true;
      return;
    }
    v.asked = key;
    // Words in the second before their send go now.
    if (forChat && heard(v)) finish(v, true);
    stopListening(v);
    // Nothing said from here is for the chat: the box takes its own answers (#5161).
    dropHeld(v, true);
    var kind = form.getAttribute('data-interaction-kind');
    var heading = form.closest('#pending-interaction').querySelector('h2');
    var title = heading ? heading.textContent.trim() : 'The agent asks something';
    var sets = form.querySelectorAll('fieldset');
    // A Codex MCP form asks questions the same way, through the same Submit.
    if ((kind !== 'question' && kind !== 'mcp_form') || !sets.length) {
      var lang = boxLanguage(v, title);
      speak(title + '. ' + SAID[lang].onScreen, function () { rest('Answer on screen'); }, lang);
      return;
    }
    v.question = { form: form, sets: Array.prototype.slice.call(sets), index: 0, retried: false,
      tapped: !!v.tapQuestion };
    askNext(v);
  }

  // The box that waited for a phrase still with the host (#5165), asked as a tap's
  // was if a tap brought it.
  function askWaitingBox(v, box) {
    v.tapQuestion = box === 'tap';
    askQuestions(questionForm());
    v.tapQuestion = false;
  }

  // What was ticked or typed in `from`, set in the same fields of `to`, as if picked
  // there, so the box's own draft keeping sees it too.
  function carryAnswers(from, to) {
    Array.prototype.forEach.call(from.querySelectorAll('input'), function (old) {
      if (!old.name || old.type === 'hidden' || old.type === 'password') return;
      var fresh = Array.prototype.filter.call(to.querySelectorAll('input'), function (input) {
        return input.name === old.name && input.type === old.type &&
          (old.type === 'text' || input.value === old.value);
      })[0];
      if (!fresh) return;
      if (old.type === 'text') {
        if (!old.value || fresh.value === old.value) return;
        fresh.value = old.value;
      } else {
        if (!old.checked || fresh.checked) return;
        fresh.checked = true;
      }
      fresh.dispatchEvent(new Event('input', { bubbles: true }));
      fresh.dispatchEvent(new Event('change', { bubbles: true }));
    });
  }

  function optionsOf(fieldset) {
    return Array.prototype.slice.call(fieldset.querySelectorAll('input[type=radio], input[type=checkbox]'));
  }

  function askNext(v) {
    var q = v.question;
    var fieldset = q.sets[q.index];
    if (!fieldset) {
      v.question = null;
      // An answer the box still lacks would block its Submit: not "Answer sent".
      if (q.form.checkValidity && !q.form.checkValidity()) {
        speak(ownLine('onScreen'), function () { rest('Answer on screen'); });
        return;
      }
      var submit = q.form.querySelector('button[name="decision"][value="accept"]');
      if (submit) submit.click();
      tone(660);
      showStatus('Answer sent');
      listen('turn');
      return;
    }
    if (fieldset.hasAttribute('data-secret') || fieldset.querySelector('input[type="password"]')) {
      v.question = null;
      speak(ownLine('secret') + ' ' + ownLine('onScreen'), function () { rest('Answer on screen'); });
      return;
    }
    // The question, then the context under it (#5755).
    var prompts = Array.from(fieldset.querySelectorAll('.interaction-prompt'));
    var text = speakable(prompts.length
      ? prompts.map(function (part) { return part.textContent; }).join('\n\n')
      : fieldset.textContent);
    var labels = optionsOf(fieldset).map(function (input) {
      var label = input.closest('label');
      var strong = label && label.querySelector('strong');
      return speakable(strong ? strong.textContent : input.value);
    });
    var lang = boxLanguage(v, [text].concat(labels).join(' '));
    var lines = [text];
    labels.forEach(function (label, i) {
      lines.push(SAID[lang].option + ' ' + (i + 1) + ', ' + label + '.');
    });
    speak(lines.join(' '), hearAnswer, lang);
  }

  // The question was read (#5628): After replies listens for the answer.
  function hearAnswer() {
    if (voice) voice.due = 'now';
    listen('question');
  }

  // A question box is read in the language it is written in, even for an owner who
  // speaks only Finnish: the Finnish voice cannot read an English question (#3572).
  function boxLanguage(v, text) {
    return wordsLanguage(text) || v.always || 'en';
  }

  // Words that picked no option (#4927): the deck tells the agent they are no choice.
  // Typing in the field afterwards makes them the person's own answer again.
  function markFree(other) {
    var id = other.name.replace(/^other__/, '');
    var form = other.form;
    if (!form || form.querySelector('input[name="voice_free"][value="' + CSS.escape(id) + '"]')) return;
    var mark = document.createElement('input');
    mark.type = 'hidden';
    mark.name = 'voice_free';
    mark.value = id;
    form.appendChild(mark);
    other.addEventListener('input', function () { mark.remove(); }, { once: true });
  }

  // A hidden field for words said to a box whose options take no typed answer. The
  // options stop being required, so the box can be sent without one picked.
  function spokenField(fieldset, options) {
    var name = options[0].name.replace(/^answer__/, 'other__');
    var field = fieldset.querySelector('input[type="hidden"][name="' + CSS.escape(name) + '"]');
    if (!field) {
      field = document.createElement('input');
      field.type = 'hidden';
      field.name = name;
      fieldset.appendChild(field);
    }
    options.forEach(function (option) { option.required = false; });
    return field;
  }

  function numbersIn(said, count) {
    var tokens = words(said).filter(function (w) {
      return ['option', 'options', 'number', 'numbers', 'and', 'vaihtoehto', 'numero', 'ja']
        .indexOf(w) < 0;
    });
    if (!tokens.length) return null;
    var picked = [];
    for (var i = 0; i < tokens.length; i++) {
      var n = /^\d+$/.test(tokens[i]) ? parseInt(tokens[i], 10) : NUMBER_WORDS[tokens[i]];
      if (!n || n > count) return null;
      if (picked.indexOf(n) < 0) picked.push(n);
    }
    return picked;
  }

  // The one option whose words are `heard`: its 1-based number, or 0 when none or
  // several are (labels such as "C++" and "C#" read the same once punctuation goes).
  function labelMatch(heard, labels) {
    var hits = [];
    for (var i = 0; i < labels.length; i++) {
      if (words(labels[i]).join(' ') === heard) hits.push(i + 1);
    }
    return hits.length === 1 ? hits[0] : 0;
  }

  // Options named by their own words, "option" or not: their 1-based numbers, or null.
  // A multi-select takes several joined by "and"; each must name exactly one option.
  function labelPick(said, labels, multi) {
    var heard = words(said).filter(function (w) {
      return ['option', 'options', 'vaihtoehto'].indexOf(w) < 0;
    }).join(' ');
    if (!heard) return null;
    var one = labelMatch(heard, labels);
    if (one) return [one];
    if (!multi) return null;
    var parts = heard.split(/ (?:and|ja) /);
    if (parts.length < 2) return null;
    var picked = [];
    for (var i = 0; i < parts.length; i++) {
      var n = labelMatch(parts[i], labels);
      if (!n) return null;
      if (picked.indexOf(n) < 0) picked.push(n);
    }
    return picked;
  }

  function optionLabels(options) {
    return options.map(function (input) {
      var label = input.closest('label');
      var strong = label && label.querySelector('strong');
      return strong ? strong.textContent : input.value;
    });
  }

  // `doubted`: Whisper doubted some of the words, so nothing is picked from them and
  // the answer is asked for again, once (the owner's decision on #3817).
  function answerQuestion(v, text, doubted) {
    var q = v.question;
    if (!q || !q.form.isConnected) { v.question = null; rest(''); return; }
    var fieldset = q.sets[q.index];
    var options = optionsOf(fieldset);
    var other = fieldset.querySelector('input.interaction-other');
    var said = words(text).join(' ');
    if (said === 'cancel') {
      v.question = null;
      speak(ownLine('onScreen'), function () { rest('Answer on screen'); });
      return;
    }
    var multi = options.length && options[0].type === 'checkbox';
    var asksAgent = q.form.getAttribute('data-interaction-kind') === 'question';
    var picked = options.length && !doubted ? numbersIn(text, options.length) : null;
    if (!picked && options.length && !doubted) {
      picked = labelPick(text, optionLabels(options), multi);
    }
    if (doubted && !q.retried) {
      q.retried = true;
      speak(ownLine('again'), hearAnswer);
      return;
    } else if (doubted) {
      v.question = null;
      speak(ownLine('onScreen'), function () { rest('Answer on screen'); });
      return;
    } else if (picked && (multi || picked.length === 1)) {
      picked.forEach(function (n) {
        var option = options[n - 1];
        option.checked = true;
        option.dispatchEvent(new Event('change', { bubbles: true }));
      });
    } else if (other || (options.length && asksAgent)) {
      // A box that takes no typed answer still hears that nothing was picked (#4927).
      if (!other) other = spokenField(fieldset, options);
      // Words that picked nothing never go out beside an option ticked before them.
      if (asksAgent) {
        options.forEach(function (option) {
          if (!option.checked) return;
          option.checked = false;
          option.dispatchEvent(new Event('change', { bubbles: true }));
        });
      }
      other.value = text;
      other.dispatchEvent(new Event('input', { bubbles: true }));
      // Only beside options: with none, the words are the answer asked for. An MCP
      // form's answer goes to a server as data, so it is never marked.
      if (options.length && asksAgent) markFree(other);
    } else if (!q.retried) {
      q.retried = true;
      speak(ownLine('number'), hearAnswer);
      return;
    } else {
      v.question = null;
      speak(ownLine('onScreen'), function () { rest('Answer on screen'); });
      return;
    }
    q.index += 1;
    q.retried = false;
    soundMic(v, 660, 'question answer accepted');
    v.endTold = true;
    askNext(v);
  }

  // ---- turn changes -------------------------------------------------------

  function onStatus() {
    var v = current();
    if (!v) return;
    var now = working();
    var was = v.working;
    v.working = now;
    if (now && !was) {
      clearTimeout(v.replyTimer);
      // Not started by a send from here: what started it was never heard (#3520).
      v.unheardTurn = !v.awaiting;
      v.noted = !!v.notedEarly && Date.now() - v.notedEarly < NOTED_EARLY_MS;
      v.notedEarly = 0;
      // A microphone that already gave up waiting stays that way until the turn
      // ends (#3456), as does one resting; a send from here is acknowledged, and that
      // listens anyway.
      if (v.mode !== 'speaking' && v.mode !== 'waiting' &&
          v.mode !== 'resting' && !v.question) {
        if (v.mode === 'listening') v.purpose = 'turn';
        else listen('turn');
      }
      watchQuiet(v);
    } else if (!now && was) {
      // Its reply is read next; nothing more is said about its work.
      v.quiet = null;
      clearTimeout(v.quietTimer);
      // Its reply is read already, as a note: the line heard is an ended turn's (#5628).
      var read = lastReply();
      v.over = read && read.id === v.spokenId ? read.id : '';
      // Words still being spoken are sent by their own 2 s of silence, not cut off here.
      waitForReply(v);
    }
  }

  // `unseen`: this page never saw the turn working, so the status may simply lag a
  // line the agent wrote midway, and the reply is not taken as final at once (#4543).
  function waitForReply(v, unseen) {
    v.awaiting = false;
    v.replyUnseen = !!unseen;
    v.replyDeadline = Date.now() + REPLY_WAIT_MAX_MS;
    settleReply(v);
  }

  function settleReply(v) {
    clearTimeout(v.replyTimer);
    var wait = finalReply() ? 0
      : Math.min(REPLY_SETTLE_MS, Math.max(0, v.replyDeadline - Date.now()));
    v.replyTimer = setTimeout(function () { speakReply(v); }, wait);
  }

  // The ended turn's own reply is on the page, unread (#4543): the agent writes its
  // last words before the turn ends, so nothing more follows them. Not when a tool
  // call, a failed line or a message to the agent comes after the newest reply: that
  // reply was said midway, or answers an earlier message, and the last one is still on
  // its way. Nor for a turn this page never saw working (`waitForReply`).
  function finalReply() {
    if (working() || voice.replyUnseen || !unreadReply(voice)) return false;
    var log = onSide(voice) ? '[data-side-view-log]' : '.transcript';
    var lines = document.querySelectorAll(
      log + ' .ev.assistant:not(.sub), ' + log + ' .ev.tool-call:not(.sub), ' +
      log + ' .ev.user:not(.sub)');
    return lines[lines.length - 1] === lastReply();
  }

  // A reply to a message sent from here that lands with the page never having seen
  // the turn start: a turn of a few seconds can begin and end between two status
  // swaps, so its end is never seen either (#3506).
  function unreadReply(v) {
    var reply = lastReply();
    return !!reply && reply.id !== v.spokenId;
  }

  // The turns of the log in order: each one's final reply, the last reply before the
  // owner's next message or the deck's (#5228). The newest turn's is the newest reply.
  // A message only queued behind the running turn (`data-queued`, as `phraseLine`
  // has it) or not sent yet ends no turn.
  function turnReplies() {
    var log = onSide(voice) ? '[data-side-view-log]' : '.transcript';
    var taken = ':not([data-queued]):not(.pending-message):not(.side-view-pending)';
    var lines = document.querySelectorAll(
      log + ' .ev.assistant:not(.sub):not(.failed), ' + log + ' .ev.user:not(.sub)' + taken +
      ', ' + log + ' .ev.deck-notice' + taken);
    var finals = [];
    var last = null;
    for (var i = 0; i < lines.length; i++) {
      var line = lines[i];
      if (line.classList.contains('assistant')) {
        if (line.querySelector('.ev-text')) last = line;
      } else if (last) {
        finals.push({ reply: last, ended: true });
        last = null;
      }
    }
    if (last) finals.push({ reply: last, ended: false });
    return { finals: finals };
  }

  // Whether the line `id`, read while a turn ran, was an ended turn's final reply (#5628).
  function turnOver(id) {
    return !!id && (voice.over === id || turnReplies().finals.some(function (final) {
      return final.ended && final.reply.id === id;
    }));
  }

  // The reply to read next (#5228): the final reply of the first turn after the last
  // one read, so replies that land while one is read are each heard, oldest first.
  // By the stable ids that survive a transcript swap; with the last one read gone
  // from the page, the newest. None when the newest was read. Only replies that
  // landed while a reading was heard are taken in turn (`landedReading`). Replies
  // that sat on the page while nothing was heard, a pause included, give way to the
  // newest, as before (#4360, #5232).
  function nextReply(v) {
    var newest = lastReply();
    if (!newest || newest.id === v.spokenId) return null;
    var seen = v.spokenId && document.getElementById(v.spokenId);
    if (!seen) return newest;
    var from = readFrom(v);
    var finals = turnReplies().finals;
    var unread = false;
    // The earliest unread one that landed during a reading, past any that did not.
    for (var i = 0; i < finals.length; i++) {
      var reply = finals[i].reply;
      if (!(seen.compareDocumentPosition(reply) & Node.DOCUMENT_POSITION_FOLLOWING)) continue;
      if (v.landedReading[reply.id] || (from && afterLine(from, reply))) return reply;
      unread = true;
    }
    return unread ? newest : null;
  }

  // Where the reading being heard started: the newest reply when its sound began, or
  // the log's top with none. Null while nothing is heard: no reading, or one whose
  // sound never began (`speak` refused it before a token) (#5232).
  function readFrom(v) {
    if (!v.reading || v.readFrom === null) return null;
    var log = document.querySelector(onSide(v) ? '[data-side-view-log]' : '.transcript');
    return (v.readFrom && document.getElementById(v.readFrom)) || log;
  }

  // Strictly after: the reply on screen when the sound began is not one landing later.
  function afterLine(from, line) {
    return from === line ? false : from.contains(line) ||
      !!(from.compareDocumentPosition(line) & Node.DOCUMENT_POSITION_FOLLOWING);
  }

  // A reading heard (#5232): the replies that landed since its sound began are kept,
  // by id, as landed during a reading. One whose sound never began keeps nothing.
  function markReadEnd(v) {
    var from = readFrom(v);
    v.readFrom = null;
    if (!from) return;
    var log = onSide(v) ? '[data-side-view-log]' : '.transcript';
    var replies = document.querySelectorAll(log + ' .ev.assistant:not(.sub):not(.failed)');
    for (var i = 0; i < replies.length; i++) {
      if (afterLine(from, replies[i])) v.landedReading[replies[i].id] = true;
    }
  }

  // Marks read every turn that ended before the running one (#5228): an unheard
  // warning sent mid-turn stands in for them, so they are not read afterwards.
  function skipEnded(v) {
    var finals = turnReplies().finals;
    var ended = null;
    for (var i = finals.length - 1; i >= 0 && !ended; i--) {
      if (finals[i].ended) ended = finals[i].reply;
    }
    if (!ended || nextReply(v) === null) return;
    var seen = v.spokenId && document.getElementById(v.spokenId);
    if (!seen || seen.compareDocumentPosition(ended) & Node.DOCUMENT_POSITION_FOLLOWING) {
      v.spokenId = ended.id;
    }
  }

  // The line just heard asked something (#6347): nothing else is said until the owner had
  // AFTER_REPLY_MS to answer, and any listening since is over. What waits is read then;
  // an answer sent meanwhile stands in for it, by the unheard warning (`dress`).
  function answerTime(v) {
    if (!v.answerUntil) return false;
    if (!v.hears || (v.mode !== 'listening' && Date.now() >= v.answerUntil)) {
      v.answerUntil = 0;
      return false;
    }
    clearTimeout(v.askedTimer);
    v.askedTimer = setTimeout(function () {
      if (current() !== v || answerTime(v)) return;
      if (working() && !endedUnread(v)) speakNote(v);
      else if (nextReply(v) || v.replyDeadline) speakReply(v);
    }, 500);
    return true;
  }

  // The unread final reply of a turn that ended before the running one (#5228): read
  // before anything of the running turn, so its note or draft never skips it.
  function endedUnread(v) {
    var reply = nextReply(v);
    var finals = reply ? turnReplies().finals : [];
    for (var i = 0; i < finals.length; i++) {
      if (finals[i].reply === reply) return finals[i].ended ? reply : null;
    }
    return null;
  }

  function speakReply(v) {
    if (current() !== v || (working() && !endedUnread(v))) return;
    // Its sound not started yet (#4684): the reply stays unread, and going on reads it.
    if (v.carryPaused) { v.replyDeadline = 0; return; }
    // A note or reply still being read finishes first; its end listens or reads the
    // next, and this reads next. A reply landing meanwhile never cuts it off (#5228).
    if (v.speaking && (v.noting || (v.reading && nextReply(v)))) {
      clearTimeout(v.replyTimer);
      v.replyTimer = setTimeout(function () { speakReply(v); }, 500);
      return;
    }
    if (answerTime(v)) return;
    // Speaking would cut off someone mid-answer: wait for their silence to send it.
    if (talking(v)) {
      clearTimeout(v.replyTimer);
      v.replyTimer = setTimeout(function () { speakReply(v); }, SEND_AFTER_MS);
      return;
    }
    // Words said before this reply wait on the fast agent: it stays unread until
    // they are sent, so they go with the unheard warning (#3520).
    if (v.relaying) {
      clearTimeout(v.replyTimer);
      v.replyTimer = setTimeout(function () { speakReply(v); }, 500);
      return;
    }
    if (questionForm()) { v.replyDeadline = 0; return; }
    var reply = nextReply(v);
    if (!reply) {
      // The reply may still be on its way: a transcript swap settles again, and the
      // deadline is the last look.
      var left = v.replyDeadline - Date.now();
      if (left > 0) {
        clearTimeout(v.replyTimer);
        v.replyTimer = setTimeout(function () { speakReply(v); }, left);
        return;
      }
      v.replyDeadline = 0;
      // Already being read (a tap replayed it): its end listens, not a timer left
      // over from before (#3520).
      if (v.speaking) return;
      // A reply already read as the turn's note: a waiting jump goes now (#3816).
      if (v.jump && !v.question) { stopListening(v); jumpNow(v); return; }
      if (v.mode === 'listening') v.purpose = 'answer';
      else listen('answer');
      return;
    }
    v.replyDeadline = 0;
    // 🎧 off (#3540): nothing is read.
    if (!v.reads) {
      v.spokenId = reply.id;
      listen(working() ? 'turn' : 'answer');
      return;
    }
    v.reading = { before: v.spokenId, last: v.lastAloud };
    v.spokenId = reply.id;
    var text = spokenPart(reply.querySelector('.ev-text'));
    if (!text) { listen(working() ? 'turn' : 'answer'); return; }
    replyRead(v, reply);
    readAloud(v, text);
    speak(text, function () {
      heardOut(v, text, true);
      // Replies that landed while this one was read follow it, in order (#5228).
      // A turn running meanwhile reads its note after them.
      // After a question it listens first (#6347).
      if (current() === v && !questionForm() &&
          (working() ? endedUnread(v) : nextReply(v)) && !answerTime(v)) {
        speakReply(v);
        return;
      }
      if (current() === v && working()) {
        setMode('idle');
        speakNote(v);
        if (v.mode === 'speaking') return;
      }
      listen(working() ? 'turn' : 'answer');
    }, spokenLanguage(v, text));
  }

  // The voice for what the agent wrote: its own words' language, else the one the
  // last message asked for. What was heard since does not change it (#3417).
  // An owner who speaks only Finnish hears the Finnish voice unless the words are
  // clearly English, such as a reply to the deck's own message (#3875).
  function spokenLanguage(v, text) {
    if (v.always) return clearlyEnglish(text) ? 'en' : v.always;
    return wordsLanguage(text) || v.answerLang || v.lang;
  }

  // The agent's first "🔊" note of a turn is read while it works. Someone mid-
  // sentence is not cut off: the note waits for their silence to send it. A short
  // turn's final reply landing before the status leaves "thinking" is read here
  // instead, once: its `spokenId` keeps the turn's end from reading it again.
  // After the note the microphone is as it was: one that gave up goes back to
  // waiting for "Hey Jarvis", or to resting, and opens
  // again only once the turn ends (#3456).
  function speakNote(v) {
    clearTimeout(v.noteTimer);
    if (current() !== v || !v.reads || !working() || v.noted || v.question) return;
    var reply = lastReply();
    if (!reply || reply.id === v.spokenId) return;
    var text = markedOpening(reply.querySelector('.ev-text'));
    if (!text) return;
    // A hidden page reads it too (#3408); a browser that will not is found by `speak`.
    if (v.mode === 'speaking' || (v.mode === 'resting' && !v.idled)) return;
    if (answerTime(v)) return;
    if (talking(v)) {
      v.noteTimer = setTimeout(function () { speakNote(v); }, SEND_AFTER_MS);
      return;
    }
    if (v.relaying) {
      v.noteTimer = setTimeout(function () { speakNote(v); }, 500);
      return;
    }
    // An earlier turn's reply not read yet goes first; its end reads this note.
    if (endedUnread(v)) { speakReply(v); return; }
    var asleep = v.mode === 'waiting';
    var idled = v.mode === 'resting';
    v.noted = true;
    v.reading = { before: v.spokenId, note: true, last: v.lastAloud };
    v.spokenId = reply.id;
    replyRead(v, reply);
    readAloud(v, text);
    speak(text, function () {
      heardOut(v, text, turnOver(reply.id));
      v.noting = false;
      // The turn ended meanwhile: its reply is read before anything listens (#3456).
      if (replyIfEnded(v)) return;
      if (working() && idled) rest('Voice mode on', true);
      else listen(!working() ? 'answer' : asleep ? 'wake' : 'turn');
    }, spokenLanguage(v, text));
    v.noting = true;
  }

  // A turn that ended while something was said in passing, with a reply not yet
  // read, reads it before listening (#3456). Words that talked over the reading,
  // or a short turn whose reply was the note just read, listen at once as before.
  function replyIfEnded(v) {
    if (current() !== v || working() || !v.replyDeadline || v.interrupted) return false;
    if (!nextReply(v) || answerTime(v)) return false;
    setMode('idle');
    showStatus('');
    settleReply(v);
    return true;
  }

  // A message just sent from here (#3444) is not answered at once (#3799): the chat
  // usually says so itself. Only when it stays silent does the fast agent speak;
  // `fast` (the fast agent's own line for the phrase and its id) is said when it has
  // nothing, else "Got it, working on it.".
  function expectVoice(v, lang, fast) {
    v.quiet = { since: Date.now(), lang: lang,
      fallback: fast ? fast.text : ACK[lang] || ACK.en, fallbackId: fast ? fast.id : '' };
    watchQuiet(v);
  }

  function quietTimes(v) {
    var control = v.form.querySelector('.voice-control');
    var attribute = control && control.getAttribute('data-voice-quiet-seconds');
    var given = String(attribute || '').trim().split(/\s+/).map(Number);
    return [(given[0] * 1000) || NARRATE_FIRST_MS, (given[1] * 1000) || NARRATE_EVERY_MS];
  }

  // Times the next quiet spell: 5 s after a send, else 30 s while the agent works,
  // counted from the last thing said. A reading stopped by a tap on 🎧 never ends
  // in `spoke`, so the next quiet spell waits for something else to be said or
  // sent: a limit the owner accepted on #3799.
  function watchQuiet(v) {
    clearTimeout(v.quietTimer);
    if (current() !== v || !v.reads) return;
    var q = v.quiet;
    if (q && !working() && Date.now() - q.since > NARRATE_GIVE_UP_MS) { v.quiet = q = null; }
    if (!q && !working()) return;
    var from = Math.max(v.voicedAt || 0, v.quietFrom || 0, q ? q.since : 0);
    var wait = quietTimes(v)[q ? 0 : 1] - (Date.now() - from);
    v.quietTimer = setTimeout(function () { quietSpell(v); }, Math.max(0, wait));
  }

  // The chat has said nothing for a while: the fast agent says what it is doing.
  function quietSpell(v) {
    if (current() !== v || !v.reads || v.narrating) return;
    var q = v.quiet;
    // Said aloud since the send: the chat answered for itself.
    if (q && (v.voicedAt || 0) > q.since) { v.quiet = null; watchQuiet(v); return; }
    // Its turn has not started yet; the status swap that starts it watches again.
    if (!working()) return;
    // A question box, even one left to answer on screen, or something being said,
    // speaks for the chat already; the box closing watches again.
    if (v.question || questionForm() || v.speaking || v.mode === 'speaking') return;
    if (v.relaying || talking(v) || answerTime(v) ||
        (v.mode === 'resting' && !v.idled)) {
      v.quietTimer = setTimeout(function () { quietSpell(v); }, SEND_AFTER_MS);
      return;
    }
    var asked = Date.now();
    var id = phraseId(asked);
    var before = v.voicedAt;
    var lang = q ? q.lang : (v.answerLang || v.always || 'en');
    var from = Math.max(v.voicedAt || 0, v.quietFrom || 0, q ? q.since : 0);
    v.narrating = true;
    var narrated = v.target;
    var ask = { session_key: v.key, run: v.run, lang: lang, id: id,
      seconds: Math.round((asked - from) / 1000) };
    // On the side chat its steps are told, by the main chat's fast agent (#4349).
    if (onSide(v)) ask.transcript_key = sideKey();
    fetch('/api/voice/narrate', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(ask)
    }).then(function (reply) { return reply.status === 200 ? reply.json() : null; })
      .catch(function () { return null; })
      .then(function (body) {
        v.narrating = false;
        if (current() !== v || v.target !== narrated) return;
        var said = body && typeof body.say === 'string' ? speakable(body.say) : '';
        // The phrase whose held line is said instead, for the voice log.
        var phrase = '';
        if (!said && q && v.quiet === q) { said = q.fallback; phrase = q.fallbackId; }
        // Nothing new while the work goes on: say so rather than nothing.
        if (!said && !q) said = STILL[lang] || STILL.en;
        if (v.quiet === q) v.quiet = null;
        v.quietFrom = Date.now();
        // The chat spoke, a box opened, the turn ended or a new send came while it
        // was asked.
        if (v.voicedAt !== before || !working() || v.question || questionForm() || v.speaking ||
            (v.quiet && v.quiet !== q) ||
            v.relaying || !said || !sayQuietly(v, said)) watchQuiet(v);
        else {
          reportSpoken(v, id, said);
          if (phrase) reportSpoken(v, phrase, said);
        }
      });
  }

  // The voice log keeps what was really said, not only what was proposed (#3799).
  function reportSpoken(v, id, text) {
    try {
      fetch('/api/voice/sent', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
        body: JSON.stringify({ session_key: v.key, id: id, spoken: text })
      }).catch(function () { /* the log then shows it as not spoken */ });
    } catch (e) { /* the log then shows it as not spoken */ }
  }

  // The fast agent's line on the chat's quiet work, said like a 🔊 note: after it
  // the microphone is as it was.
  function sayQuietly(v, text) {
    if (v.mode === 'speaking' || (v.mode === 'resting' && !v.idled)) return false;
    if (talking(v) || answerTime(v)) return false;
    var asleep = v.mode === 'waiting';
    var idled = v.mode === 'resting';
    speak(text, function () {
      v.noting = false;
      owesListening(v);
      if (replyIfEnded(v)) return;
      if (working() && idled) rest('Voice mode on', true);
      else listen(!working() ? 'answer' : asleep ? 'wake' : 'turn');
      if (working()) speakNote(v);
    }, spokenLanguage(v, text));
    v.noting = true;
    return true;
  }

  // ---- the reply being written (#4543) ----------------------------------------

  // The runtime sends the 🔊 text block the agent is writing, a sentence at a time,
  // marked `first` (the turn's first one), `later` or `unknown`. A first one is read
  // as it is written; the others once the message ended the turn, or sooner, once
  // their 🔊 paragraph is closed and more text follows it (#4924): a final answer goes
  // on with its detail, while a note written before a tool call never did (0 of 48
  // in the owner's voice turns, against 117 of 157 final answers). Holds are
  // checked once, before the first sentence; after it the paragraph is read to its end,
  // waiting for each next sentence, and only then is it heard. The finished line
  // carries the same message id: the reading takes from it what the draft did not
  // have, or, when they differ or the draft stalls, the line is read whole instead.
  var DRAFT_STALL_MS = 6000;
  // How long a first note read while the page still showed idle counts for the
  // working edge that follows it.
  var NOTED_EARLY_MS = 30000;

  function draftPayload(slot) {
    var el = slot.querySelector('[data-draft]');
    if (!el) return null;
    try { return JSON.parse(el.getAttribute('data-draft')); } catch (e) { return null; }
  }

  // The draft's 🔊 paragraph, read as the finished line's would be, whether it is
  // whole (a blank line after it, or the block ended), and whether more text follows
  // it in the block, the mark of a final answer (#4924).
  function draftParagraph(d) {
    var text = String(d.text || '').replace(/^\s+/, '');
    if (text.indexOf(MARK) !== 0) return null;
    text = text.slice(MARK.length);
    // Where the rendered line's paragraph ends (`blocks`): a blank line, or a line
    // that opens a list, heading, quote, table or code block.
    var gap = /\n\s*\n|\n(?=[ \t]*(```|~~~|\||#|[-*+] |\d+\. |>))/.exec(text);
    var more = !!gap && /\S/.test(text.slice(gap.index + gap[0].length));
    if (gap) text = text.slice(0, gap.index);
    // Raw markdown: a link reads as its words, as on the page.
    text = text.replace(/\[([^\]]*)\]\([^)]*\)/g, '$1');
    return { text: speakable(text), closed: !!gap || !!d.complete, more: more };
  }

  function bare(text) { return text.replace(/[^\p{L}\p{N}]+/gu, '').toLowerCase(); }

  // What of `full` comes after the words `said`, letters and digits compared, or null
  // when `full` does not open with them.
  function restAfter(full, said) {
    var want = bare(said);
    if (bare(full).slice(0, want.length) !== want) return null;
    var count = 0;
    var i = 0;
    for (; i < full.length && count < want.length; i++) {
      if (/[\p{L}\p{N}]/u.test(full[i])) count++;
    }
    return full.slice(i).replace(/^[^\p{L}\p{N}"'“‘(]+/u, '').trim();
  }

  // The finished line of message `id` that holds a 🔊 paragraph.
  function draftRow(v, id) {
    var log = chatLog(v.target);
    if (!log) return null;
    var rows = log.querySelectorAll('.ev.assistant:not(.sub)[data-message-id]');
    for (var i = 0; i < rows.length; i++) {
      if (rows[i].getAttribute('data-message-id') !== id) continue;
      var text = rows[i].querySelector('.ev-text');
      if (text && markedPart(text) !== null) return rows[i];
    }
    return null;
  }

  // Why voice mode would not start reading now, as the voice log records it.
  function draftHold(v) {
    if (v.speaking || v.mode === 'speaking') return 'speaking';
    if (talking(v)) return 'talking';
    if (answerTime(v)) return 'answer time';
    if (v.relaying) return 'relaying';
    if (v.question || questionForm()) return 'question';
    if (v.mode === 'resting' && !v.idled) return 'resting';
    if (endedUnread(v)) return 'unread';
    return '';
  }

  // The phrases a draft answers: on this chat, not voiced yet, and with no user line
  // of the chat after their own, as `ownReply` has it for a line on the page (#4360).
  function draftOwn(v) {
    var log = chatLog(v.target);
    var users = log
      ? log.querySelectorAll('.ev.user[data-event-seq]:not(.sub):not([data-queued])') : [];
    var last = -1;
    for (var i = 0; i < users.length; i++) {
      last = Math.max(last, parseInt(users[i].getAttribute('data-event-seq'), 10));
    }
    return answerClocks(v).filter(function (clock) {
      if (clock.target !== v.target || !clock.head || clock.lineSeq == null) return false;
      return !clock.voice && clock.lineSeq >= last;
    });
  }

  // The phrases this reading answers: their answer is on the page from now.
  function draftClocks(v) {
    replyArrived(v, v.target);
    var now = Date.now();
    return draftOwn(v).map(function (clock) {
      if (!clock.shown) {
        clock.shown = now;
        timed(v, clock);
      }
      return clock;
    });
  }

  function onDraft(v, d) {
    if (current() !== v || !v.reads) return;
    var live = v.draft;
    // Stopped some other way: talked over, a tap, the page hidden.
    if (live && v.speaking !== live.token) live = dropDraft(v);
    if (!d || !d.message_id) return;
    v.draftSeen = v.draftSeen || {};
    // Only a message first seen before its finished line: a reconnect's or a
    // late one is read from that line, as before.
    if (!(d.message_id in v.draftSeen)) v.draftSeen[d.message_id] = !draftRow(v, d.message_id);
    if (live) {
      if (live.id === d.message_id) moreDraft(v, live, d);
      return;
    }
    if (v.draftSeen[d.message_id] !== true) return;
    if (d.voice === 'first' && v.noted) return;
    var para = draftParagraph(d);
    if (!para || !para.text) return;
    // A later block: the final answer, once its message ended the turn or its 🔊
    // paragraph has more text after it (#4924); never a note before a tool call.
    // A block that ended with no stop reason yet waits for it: the runtime sends the
    // block's end before the message's, and a tool call may still follow.
    if (d.voice !== 'first' && d.stop_reason !== 'end_turn' &&
        (d.stop_reason || d.complete || !para.more)) return;
    v.draftSeen[d.message_id] = 'read';
    var hold = draftHold(v);
    if (hold) {
      draftOwn(v).forEach(function (clock) {
        if (!clock.waited) clock.waited = hold;
      });
      // An earlier turn's reply is read first; its end reads this one's note (#5228).
      if (hold === 'unread') speakReply(v);
      return;
    }
    var first = d.voice === 'first';
    var draft = { id: d.message_id, said: para.text, first: first, noted: v.noted,
      asleep: v.mode === 'waiting', idled: v.mode === 'resting' };
    v.reading = { before: v.spokenId, note: first, last: v.lastAloud };
    if (first) v.noted = true;
    // A turn no send started (a background task's) shows working only after its first
    // note: that edge must not make the turn's next note look like its first.
    if (first && !working()) v.notedEarly = Date.now();
    v.readClocks = draftClocks(v);
    readAloud(v, para.text);
    v.draft = draft;
    var token = speak(para.text, function () { draftEnded(v, draft); },
      spokenLanguage(v, para.text), true);
    if (!token || v.speaking !== token) {
      v.draft = null;
      return;
    }
    draft.token = token;
    token.draft = draft;
    // A reply read now keeps the turn's end from reading it again (`speakReply`).
    v.noting = true;
    draftLanded(v);
    if (v.draft !== draft) return;
    if (para.closed) closeDraft(v, draft, []);
    else watchDraft(v, draft);
  }

  function moreDraft(v, draft, d) {
    if (draft.closed) return;
    var para = draftParagraph(d);
    if (!para) return;
    var rest = restAfter(para.text, draft.said);
    if (rest === null) { draftStalled(v, draft); return; }
    draftAloud(v, draft, para.text);
    var more = rest ? sentences(rest) : [];
    if (para.closed) closeDraft(v, draft, more);
    else if (more.length) {
      draft.token.played.more(more, false);
      watchDraft(v, draft);
    }
  }

  function closeDraft(v, draft, more) {
    draft.closed = true;
    clearTimeout(draft.stall);
    draft.token.played.more(more, true);
  }

  // No next sentence for DRAFT_STALL_MS while the reading waits for one: the
  // paragraph was not heard whole, and its finished line is read from its start.
  function watchDraft(v, draft) {
    clearTimeout(draft.stall);
    draft.stall = setTimeout(function () {
      if (v.draft !== draft || v.speaking !== draft.token || draft.closed) return;
      var played = draft.token.played;
      if (played && played.waiting && played.index >= played.parts.length) {
        draftStalled(v, draft);
      } else {
        watchDraft(v, draft);
      }
    }, DRAFT_STALL_MS);
  }

  function draftStalled(v, draft) {
    clearTimeout(draft.stall);
    draft.stalled = true;
    v.draft = null;
    v.noting = false;
    var before = v.reading ? v.reading.before : v.spokenId;
    stopSpeaking(v);
    v.spokenId = before;
    v.noted = draft.noted;
    setMode('idle');
    if (!working() && v.replyDeadline) { settleReply(v); return; }
    if (working()) speakNote(v);
    if (v.mode !== 'speaking') listen(working() ? 'turn' : 'answer');
  }

  // The finished line of the message being read reached the page.
  function draftLanded(v) {
    var draft = v.draft;
    if (draft && v.speaking !== draft.token) draft = dropDraft(v);
    if (!draft) {
      // Read to its end, or stopped by a tap or talk, before its line came: that line
      // is the one just read, as a note cut off is today (`speakNote`).
      var done = v.draftDone;
      var row = done && draftRow(v, done.id);
      if (!row) return;
      v.draftDone = null;
      var text = markedPart(row.querySelector('.ev-text'));
      if (text !== null && (done.cut || bare(text) === bare(done.said))) v.spokenId = row.id;
      return;
    }
    if (draft.rowId) return;
    var landed = draftRow(v, draft.id);
    if (!landed) return;
    draft.rowId = landed.id;
    v.spokenId = landed.id;
    if (draft.closed) return;
    var full = markedPart(landed.querySelector('.ev-text'));
    var rest = full === null ? null : restAfter(full, draft.said);
    if (rest === null) { draftStalled(v, draft); return; }
    draftAloud(v, draft, full);
    closeDraft(v, draft, rest ? sentences(rest) : []);
  }

  // A draft reading something else stopped (a tap, talk, the page hidden): its line,
  // when it lands, counts as read. Returns null for the caller's `live`.
  function dropDraft(v) {
    var draft = v.draft;
    v.draft = null;
    if (!draft) return null;
    clearTimeout(draft.stall);
    if (!draft.rowId) v.draftDone = { id: draft.id, said: draft.said, cut: true };
    return null;
  }

  function draftEnded(v, draft) {
    clearTimeout(draft.stall);
    if (v.draft === draft) v.draft = null;
    v.noting = false;
    heardOut(v, draft.said, turnOver(draft.rowId));
    // Ended while it still waited for sentences: talked over (`spoke` ends it), so
    // its line counts as read, as after a tap (`dropDraft`).
    if (!draft.rowId) {
      v.draftDone = { id: draft.id, said: draft.said, cut: !draft.closed && !draft.stalled };
    }
    // The turn ended meanwhile: its reply is read before anything listens (#3456).
    if (replyIfEnded(v)) return;
    if (v.question) listen('question');
    else if (working() && draft.idled) rest('Voice mode on', true);
    else listen(!working() ? 'answer' : draft.asleep ? 'wake' : 'turn');
  }

  function onSse(event) {
    var target = event.target;
    if (!target || !current()) return;
    // Only the chat voice mode follows counts (#4349): the other's replies, status and
    // question boxes wait, unheard.
    var side = onSide(voice);
    var sideStatus = !!(target.hasAttribute && target.hasAttribute('data-side-status'));
    var sideLog = !!(target.hasAttribute && target.hasAttribute('data-side-view-log'));
    var mainLog = !!(target.classList && target.classList.contains('transcript'));
    if (target.id === 'session-status' || sideStatus) {
      if (sideStatus === side) onStatus();
    } else if (mainLog || sideLog) {
      // Timed whichever chat it is in, read or not (#4360).
      replyArrived(voice, sideLog ? 'side' : 'main');
      if (sideLog !== side) return;
      draftLanded(voice);
      if (voice.replyDeadline && Date.now() < voice.replyDeadline) settleReply(voice);
      else if (working()) speakNote(voice);
      else if (voice.awaiting && unreadReply(voice)) waitForReply(voice, true);
    } else if (target.id === 'voice-draft-slot' ||
        (target.hasAttribute && target.hasAttribute('data-side-draft'))) {
      if ((target.id !== 'voice-draft-slot') === side) onDraft(voice, draftPayload(target));
    } else if (target.id === 'pending-interaction-slot') {
      if (!side) onInteraction();
    }
  }

  // The question box came or went. Also reached by the page's own refresh of the
  // box, which a reconnected stream does not re-send (#3799); each box is asked once.
  function onInteraction() {
    var form = questionForm();
    if (form) { askQuestions(form); return; }
    if (voice.question) {
      voice.question = null;
      voice.asked = null;
      listen(working() ? 'turn' : 'answer');
    }
    // The work goes on after the box: its quiet spells count again.
    watchQuiet(voice);
  }

  function onSwap(event) {
    var target = event.target;
    if (target && target.id === 'pending-interaction-slot' && current() &&
        !onSide(voice)) onInteraction();
  }

  // The box's switch moved (#4349). Voice mode stays on, as it is the same chat's page.
  // What is being read stops, as heard only in part; words heard but not yet sent are
  // let go of, since the box now holds the other chat's draft. What each chat had read
  // aloud is kept apart, so a main reply that landed meanwhile is not read on the way
  // back: the next message tells the agent it went unheard (#3520).
  function switchTo(v, to) {
    if (v.target === to) return;
    v.seen[v.target] = { spokenId: v.spokenId, lastAloud: v.lastAloud,
      cutReading: v.cutReading, cutHeard: v.cutHeard, unheardTurn: v.unheardTurn };
    if (v.speaking || v.mode === 'speaking') {
      stopSpeaking(v);
      v.noting = false;
      setMode('idle');
    }
    if (listeningMode(v)) stopListening(v);
    dropHeld(v);
    v.seen[v.target].cutReading = v.cutReading;
    v.seen[v.target].cutHeard = v.cutHeard;
    v.seen[v.target].lastAloud = v.lastAloud;
    // Each chat keeps where its own last reading ended (#5232).
    v.seen[v.target].landedReading = v.landedReading;
    clearTimeout(v.replyTimer);
    clearTimeout(v.noteTimer);
    clearTimeout(v.quietTimer);
    v.replyDeadline = 0;
    v.answerUntil = 0;
    v.due = false;
    v.quiet = null;
    v.awaiting = false;
    v.noted = false;
    v.interrupted = '';
    v.heldFor = '';
    v.question = null;
    v.asked = null;
    v.target = to;
    v.working = working();
    var kept = v.seen[to];
    if (kept) {
      v.spokenId = kept.spokenId;
      v.lastAloud = kept.lastAloud;
      v.cutReading = kept.cutReading;
      v.cutHeard = kept.cutHeard || null;
      v.unheardTurn = kept.unheardTurn || v.working;
      v.landedReading = kept.landedReading || {};
    } else {
      // Only replies that arrive from now on are read, as when voice mode starts.
      var shown = lastReply();
      v.spokenId = shown ? shown.id : null;
      v.cutReading = false;
      v.cutHeard = null;
      v.unheardTurn = v.working;
      v.landedReading = {};
    }
    showStatus('');
    function next() {
      if (current() !== v || v.target !== to) return;
      var form = questionForm();
      if (form && v.reads) askQuestions(form);
      else listen(working() ? 'turn' : 'answer');
      watchQuiet(v);
    }
    if (v.reads) speak(ownLine(to === 'side' ? 'toSide' : 'toMain'), next);
    else next();
  }

  document.addEventListener('agentdeck:side-mode', function (event) {
    var v = current();
    if (!v) return;
    // Back from the side chat on the deck chat: the conversation takes over (#6348).
    if (onSide(v) && conversation && conversation.only(v.form)) {
      var form = v.form;
      off('', true);  // what it carries says whether 🎤 was on
      on(form);
      return;
    }
    switchTo(v, event.detail && event.detail.mode === 'side' ? 'side' : 'main');
  });

  // ---- on and off ---------------------------------------------------------

  function wakeLock() {
    var v = voice;
    if (!v || !navigator.wakeLock || v.lock || document.hidden) return;
    navigator.wakeLock.request('screen').then(function (lock) {
      if (voice === v) v.lock = lock;
      else lock.release();
    }).catch(function () { /* not allowed here */ });
  }

  // Voice mode is on while 🎧 reads aloud or 🎤 listens (#3540). Whichever is
  // tapped first starts it, inside that tap, which is what lets a phone play and
  // record later; with both off it ends.
  function on(form) {
    if (heldAbove()) return null;
    var input = form && form.querySelector('textarea[name="message"]');
    var control = form && form.querySelector('.voice-control');
    if (!input || !control) return null;
    // The deck chat has the conversation and nothing else (#6348): every way in ends here.
    if (conversation && conversation.only(form) && control.hasAttribute('data-host-speech')) {
      if (!conversing()) {
        var kept = carried();
        forget();
        if (spare) spare.close().catch(function () { /* closed */ });
        spare = null;
        conversation.startOnly(!!kept && !kept.hears);  // 🎤 off stays off
      }
      return null;
    }
    // A running dictation would hear "Voice mode on": its own stop keeps what it
    // heard, then voice mode starts.
    if (conversing()) conversation.stop();
    stopDictation();
    var audio = spare;
    spare = null;
    try { audio = audio || (Context ? new Context() : null); } catch (e) { audio = null; }
    if (!control.hasAttribute('data-host-speech') || !audio) {
      if (audio && audio.close) audio.close();
      var status = control.querySelector('.speech-status');
      if (status && !audio) setStatus(status, 'Voice mode can’t play audio here');
      return null;
    }
    voice = {
      key: sessionKey(), form: form, input: input,
      button: control.querySelector('[data-voice-button]'),
      mic: form.querySelector('[data-voice-mic]'),
      status: control.querySelector('.speech-status'), line: control.getAttribute('data-voice-line'),
      lineFi: control.getAttribute('data-voice-line-fi'), lang: 'en', acked: [], aloud: [],
      unheard: control.getAttribute('data-voice-unheard'),
      short: control.getAttribute('data-voice-short'),
      // The one language this owner speaks, when set: no guessing it (#3525).
      always: control.getAttribute('data-voice-language') === 'fi' ? 'fi' : '',
      idleMs: (Number(control.getAttribute('data-voice-idle-seconds')) * 1000) || IDLE_LISTEN_MS,
      wake: control.getAttribute('data-voice-wake') || 'whisper',
      skipClear: control.hasAttribute('data-voice-skip-clear'),
      audio: audio, mode: 'idle', phrases: [], base: '', working: working(),
      blocked: {}, run: Date.now().toString(36) + Math.random().toString(36).slice(2),
      reads: false, hears: false, after: false, target: switchShown(), seen: {},
      landedReading: {}, readFrom: null
    };
    document.documentElement.classList.add('voice-on');
    wakeLock();
    var v = voice;
    // The literal above read the main chat's status: the side chat's when it is shown.
    v.working = working();
    // Who started a turn already running is not known: it counts as unheard (#3520).
    v.unheardTurn = v.working;
    warmFast(v);
    // Only replies that arrive from now on are read, not the one already on screen.
    var shown = lastReply();
    v.spokenId = shown ? shown.id : null;
    return v;
  }

  // 🎧 on: replies and 🔊 notes are read aloud. Speaking inside the tap is what
  // lets iOS speak later without one. Carried on to a chat just opened (`quiet`),
  // it says nothing: the owner does not want "Voice mode on." with every new chat
  // (#4007). Only a jump's "Now in: <chat>" is still said there.
  function startReading(v, quiet) {
    v.reads = true;
    remember(v);
    tellPresses();
    v.button.setAttribute('aria-pressed', 'true');
    v.button.title = 'Reading replies aloud — tap to stop';
    var question = !v.question && questionForm();
    var line = v.arrival || (quiet ? '' : ownLine('on'));
    v.arrival = '';
    function next() {
      if (question) askQuestions(question);
      else if (v.question) listen('question');
      else listen(working() ? 'turn' : 'answer');
    }
    if (line) speak(line, next);
    // With 🎤 on too, its own start listens or asks next.
    else if (!v.hears) next();
  }

  // 🎧 tapped while something is read (#3779): that reading stops, as heard only
  // in part, and 🎧 stays on. What it would have done at its end follows: a reply
  // that landed meanwhile is still read, and listening carries on as 🎤 has it.
  var HUSHED = 'Stopped reading';
  var HUSHED_MS = 2500;

  function hush(v) {
    var noting = v.noting;
    v.noting = false;
    // Stopped, After replies only waits for the name until the next reading's end or a
    // tap on 🎤, by the owner's decision (#5628); so does a note read before it.
    v.due = false;
    if (v.question) v.question.tapped = false;
    stopSpeaking(v);
    if (v.question) listen('question');
    else if (!(noting && replyIfEnded(v))) listen(working() ? 'turn' : 'answer');
    if (current() !== v) return;
    var after = v.status ? v.status.textContent : '';
    showStatus(HUSHED);
    setTimeout(function () {
      if (current() === v && v.status.textContent === HUSHED) showStatus(after);
    }, HUSHED_MS);
  }

  // 🎧 off ends voice mode, 🎤 with it (#4025): the microphone is let go of, and
  // nothing listens, for "Hey Jarvis" or otherwise, until 🎤 or 🎧 is tapped again.
  // Words heard but not yet sent are taken back, as 🎤 off does.
  function stopReading(v) {
    if (listeningMode(v)) restoreDraft(v);
    off('');
  }

  // 🎤 on: it listens until 🎤 is tapped again. Something being read is heard out
  // first, except for a tap to talk now (`v.once`).
  function startHearing(v) {
    if (v.relaying) return;
    v.hears = true;
    remember(v);
    if (v.question) v.question.tapped = true;
    // Not in the app's background without headphones: `listen` pauses it (#4860).
    if (!v.captureReady && appAllowsVoice()) openMicrophone(v);
    if (v.audio && v.audio.resume) v.audio.resume();
    wakeLock();
    showMic(v);
    if (v.mode === 'speaking') {
      if (!v.once) return;
      stopSpeaking(v);
    }
    if (v.question) { listen('question'); return; }
    // A question box already open when 🎤 started voice mode, which only 🎧 asks
    // otherwise: the tap answers it, rather than sending a chat message.
    var form = questionForm();
    if (form) {
      v.asked = null;
      v.tapQuestion = true;
      askQuestions(form);
      v.tapQuestion = false;
      return;
    }
    listen(working() ? 'turn' : 'answer');
  }

  // 🎤 off: the microphone is let go of and words not yet sent are taken back; it
  // comes back on in Jarvis.
  function stopHearing(v) {
    if (v.mode === 'listening' && !v.endTold) soundMic(v, 330, 'listening ended: 🎤 off');
    v.hears = false;
    v.after = false;
    v.once = false;
    remember(v);
    if (listeningMode(v)) {
      restoreDraft(v);
      stopListening(v);
      showStatus('');
    }
    closeMicrophone(v);
    showMic(v);
    if (!v.reads && v.mode !== 'speaking') off('');
  }

  // Paused (a hidden tab the browser would not serve, dictation, a listener that
  // would not start): a tap on either button goes on, reading what was missed.
  function paused(v) {
    return v.mode === 'resting' && !v.question && !v.idled;
  }

  // `leaving`: the chat it was on in went away, not voice mode: the next chat
  // opened starts it again, on the audio this one played through.
  function off(why, leaving) {
    var v = voice;
    if (!v) return;
    // A jump still waiting goes now when voice mode is turned off, and is dropped when
    // the page left the deck chat some other way (#3816).
    var jump = !leaving && v.jump;
    v.jump = null;
    clearTimeout(v.jumpTimer);
    if (jump) setTimeout(jump.go, 0);
    if (!leaving) forget();
    if (!leaving && v.mode === 'listening') soundMic(v, 330, 'listening ended: ' + (why || 'voice mode off'));
    stopListening(v);
    stopSpeaking(v);
    clearTimeout(v.replyTimer);
    clearTimeout(v.noteTimer);
    clearTimeout(v.quietTimer);
    voice = null;
    tellPresses();
    // Its fast agent and memory go with it (#3444).
    try {
      fetch('/api/voice/end', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
        body: JSON.stringify({ session_key: v.key, run: v.run })
      }).catch(function () { /* it closes itself when idle */ });
    } catch (e) { /* it closes itself when idle */ }
    announce('off');
    v.button.setAttribute('aria-pressed', 'false');
    v.button.removeAttribute('data-voice-state');
    v.button.title = 'Read replies aloud';
    if (v.mic) {
      v.mic.removeAttribute('data-voice-hears');
      v.mic.removeAttribute('data-voice-state');
      v.mic.title = MIC_TITLE.plain;
    }
    if (v.lock) { try { v.lock.release(); } catch (e) { /* gone */ } }
    closeMicrophone(v);
    if (leaving && v.audio && v.audio.state === 'running') {
      if (spare && spare.close) { try { spare.close(); } catch (e) { /* closed */ } }
      spare = v.audio;
    } else if (v.audio && v.audio.close) {
      // Its last beep is heard out (#5628).
      setTimeout(function () { try { v.audio.close(); } catch (e) { /* closed */ } }, LAST_BEEP_MS);
    }
    if (v.status) {
      setStatus(v.status, why || '');
      if (why) setTimeout(function () { if (!voice) v.status.hidden = true; }, 4000);
    }
  }

  // ---- into the next chat (#3548) -------------------------------------------

  // Kept for this tab only: a phone app opened again later starts with it off.
  // The chat's key goes with it: 🎤 alone starts again only in the same chat.
  function remember(v) {
    var hears = !!v.hears;
    try {
      if (v.reads || hears) {
        sessionStorage.setItem(CARRY_KEY, JSON.stringify({ reads: !!v.reads, hears: hears, room: !v.after, key: v.key }));
      } else {
        sessionStorage.removeItem(CARRY_KEY);
      }
    } catch (e) { /* this chat only */ }
  }

  function forget() {
    try { sessionStorage.removeItem(CARRY_KEY); } catch (e) { /* not stored */ }
  }

  function carried() {
    var kept = null;
    try { kept = JSON.parse(sessionStorage.getItem(CARRY_KEY) || 'null'); } catch (e) { kept = null; }
    return kept && (kept.reads || kept.hears) ? kept : null;
  }

  // A chat opened with voice mode on in the one left: it starts at once as the
  // taps left it. A browser that will not play without a tap on this page (a
  // full load) pauses it instead, and a tap on 🎧 or 🎤 goes on
  // (a kiosk also tries by itself, `keepStarting`). 🎤 on its own,
  // used like dictation, starts again only in the same chat (a reload): any other
  // chat or Work opens with it off, a move asked for by voice included (#4051).
  // A page open in a frame over the deck chat, whose voice mode stays there (#4959,
  // deck_voice_hold.js): voice mode never starts here, nor touches what the tab carries.
  function heldAbove() {
    try {
      var above = window.parent !== window && window.parent.AgentDeckDeckVoiceHold;
      return !!(above && above.frameOf(window));
    } catch (e) { return false; }
  }

  function carryOn() {
    if (heldAbove() || conversing()) return;
    // In the app, not before it has said whether voice may go on (#4860): once.
    if (app.inApp && app.allowed === null) {
      if (app.held.indexOf(carryOn) < 0) app.held.push(carryOn);
      return;
    }
    var kept = !current() && carried();
    if (kept && !kept.reads && kept.key !== sessionKey()) {
      forget();
      arrived();
      return;
    }
    var button = kept && document.querySelector('form [data-voice-button]');
    if (!button) return;
    var v = on(button.closest('form'));
    if (!v) return;
    v.carrying = true;
    v.arrival = arrived();
    var hears = !!kept.hears;
    // Without 🎧 there is no After replies (#5628).
    v.after = kept.room === false && !!kept.reads;
    function go() {
      if (voice !== v || !v.carrying) return;
      v.carrying = false;
      v.hears = hears;
      // The app said no (in the background without headphones): paused with the
      // microphone never opened, until headphones come back or a tap (#4860).
      if (!appAllowsVoice()) {
        v.reads = !!kept.reads;
        if (v.reads) v.button.setAttribute('aria-pressed', 'true');
        remember(v);
        background(v, 'headphones');
        return;
      }
      if (kept.reads) startReading(v, true);
      if (hears) startHearing(v);
    }
    if (v.audio.state === 'running') { survives(true); go(); return; }
    setTimeout(function () {
      if (voice !== v || !v.carrying || v.audio.state === 'running') return;
      v.reads = !!kept.reads;
      v.hears = hears;
      if (v.reads) v.button.setAttribute('aria-pressed', 'true');
      v.carrying = false;
      remember(v);
      survives(false);
      rest(CARRY_PAUSED);
      if (document.querySelector('[data-kiosk]')) keepStarting(v);
    }, CARRY_START_MS);
    try { v.audio.resume().then(function () {
      if (voice === v && v.carrying) survives(true);
      go();
    }, function () { /* the pause above */ }); } catch (e) { /* paused */ }
  }

  // A kiosk may show no 🎧 to tap, so the pause above would leave it deaf (#4684): it
  // tries its sound again until it starts, then goes on as after a tap, or until a tap
  // does (`resumeFromPause`). Not in its quiet hours: the morning's first try goes on.
  // It stays a rest meanwhile, so a deploy's reload is not held.
  function keepStarting(v) {
    v.carryPaused = true;
    logCarry(v, 'paused');
    function again() {
      if (voice !== v || !v.carryPaused) return;
      // Listening was turned on some other way.
      if (v.captureReady) { v.carryPaused = false; return; }
      if (!quietNight()) {
        // Only from a rest: anything being read as the sound starts is heard out first.
        if (v.audio.state === 'running' && v.mode === 'resting') {
          survives(true);
          logCarry(v, 'started');
          v.carryPaused = false;
          resumeFromPause(v);
          return;
        }
        try { v.audio.resume().then(null, function () { /* tried again */ }); } catch (e) { /* tried again */ }
      }
      setTimeout(again, CARRY_RETRY_MS);
    }
    setTimeout(again, CARRY_RETRY_MS);
  }

  // A kiosk's pause and its end, for the wake log, so a deaf kiosk can be explained
  // later (#4684): 'paused', then 'started' by itself or 'tapped'; best effort.
  function logCarry(v, state) {
    var kiosk = document.querySelector('[data-kiosk]');
    fetch('/api/speech/wake-log', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
      body: JSON.stringify({ carry: state, kiosk: kiosk ? kiosk.getAttribute('data-kiosk') : '', audio: v.audio.state })
    }).catch(function () { /* only logged */ });
  }

  // ---- jumping to another chat (#3816) ---------------------------------------

  // The chat shown asked to move this page to another chat: with voice mode on here, it
  // waits until the turn has ended and its reply was read, and `listen` makes it. Said
  // when voice mode is off here: chat_jump.js moves at once.
  window.AgentDeckVoiceJump = function (jump, go) {
    if (conversing()) {
      return conversation.jump(function () {
        arriving(jump.title);
        go();
      });
    }
    var v = current();
    if (!v) return false;
    clearTimeout(v.jumpTimer);
    v.jump = { title: String(jump.title || ''), go: go };
    v.jumpTimer = setTimeout(function () { if (current() === v) jumpNow(v); }, JUMP_WAIT_MS);
    // The turn already ended and its reply was read: nothing is left to hear here.
    if (!working() && !v.relaying && !v.replyDeadline && v.mode !== 'speaking' &&
        !v.question && !unreadReply(v)) {
      jumpNow(v);
    }
    return true;
  };

  function jumpNow(v) {
    var jump = v.jump;
    if (!jump) return;
    v.jump = null;
    clearTimeout(v.jumpTimer);
    arriving(jump.title);
    jump.go();
  }

  function arriving(title) {
    try {
      sessionStorage.setItem(ARRIVE_KEY, JSON.stringify({ title: String(title || ''), at: Date.now() }));
    } catch (e) { /* said as "Voice mode on." */ }
  }

  function goTo(path) {
    if (window.AgentDeckChatJump) AgentDeckChatJump.go(path);
    else location.assign(path);
  }

  // The line said on arriving by a jump, once: "Now in: <the chat's title>". One left
  // from a jump that never arrived with voice mode on is old by the next chat opened.
  var ARRIVE_MS = 30000;
  function arrived() {
    var kept = null;
    try {
      kept = JSON.parse(sessionStorage.getItem(ARRIVE_KEY) || 'null');
      sessionStorage.removeItem(ARRIVE_KEY);
    } catch (e) { kept = null; }
    if (!kept || !(Date.now() - kept.at < ARRIVE_MS)) return '';
    var title = speakable(String(kept.title || '').replace(/[^\p{L}\p{N}\s.,:'!?#-]+/gu, ' '))
      .replace(/[\s.!?:,]+$/, '');
    return title ? ownLine('now') + ' ' + title + '.' : '';
  }

  // ---- the old device-kept mode (#3540) ---------------------------------------

  try { localStorage.removeItem(OLD_LISTEN_KEY); } catch (e) { /* not stored here */ }

  // Dictation and voice mode would fight over the microphone: a dictation running
  // when voice mode is about to listen is stopped by its own button, keeping what
  // it heard.
  var releasing = false;
  function stopDictation() {
    var mic = document.querySelector('[data-speech-button][aria-pressed="true"]');
    if (!mic) return;
    releasing = true;
    try { mic.click(); } finally { releasing = false; }
  }

  document.addEventListener('htmx:load', carryOn);

  // ---- the buttons ----------------------------------------------------------

  // A long press on 🎤 opens the menu of how it listens (#3787); the click that
  // follows it is swallowed.
  var LONG_PRESS_MS = 600;
  var pressTimer = null;
  var longPressed = false;
  document.addEventListener('pointerdown', function (event) {
    var mic = event.target.closest && event.target.closest('[data-voice-mic]');
    if (!mic) return;
    longPressed = false;
    clearTimeout(pressTimer);
    pressTimer = setTimeout(function () {
      pressTimer = null;
      longPressed = true;
      openMenu(mic);
    }, LONG_PRESS_MS);
  });
  ['pointerup', 'pointercancel'].forEach(function (type) {
    document.addEventListener(type, function () {
      clearTimeout(pressTimer);
      pressTimer = null;
    }, true);
  });
  // A long press on a phone opens the context menu instead of ending the press.
  document.addEventListener('contextmenu', function (event) {
    if (event.target.closest && event.target.closest('[data-voice-mic]')) event.preventDefault();
  });

  function menuOf(mic) {
    var control = mic.closest('.speech-control');
    return control && control.querySelector('[data-voice-mic-menu]');
  }

  // Which item is ticked: Off while 🎤 is off, else Jarvis or After replies.
  function openMenu(mic) {
    var menu = menuOf(mic);
    if (!menu) return;
    var v = current();
    var picked = !(v && v.hears) ? 'off' : v.after ? 'after' : 'jarvis';
    // The deck chat's conversation always listens after every reply, so it has no such
    // choice (#6103).
    var talks = !!conversation && conversation.only(mic.closest('form'));
    // Jarvis only with 🎧 on (#4201): without it, 🎤 waits for no name.
    var jarvis = menu.querySelector('[data-voice-mic-mode="jarvis"]');
    // The AirPods press records (#5003): the Android app only.
    var pressLog = menu.querySelector('[data-voice-press-log]');
    if (pressLog) pressLog.hidden = !app.inApp;
    menu.querySelectorAll('[data-voice-mic-mode]').forEach(function (item) {
      item.setAttribute('aria-checked', item.getAttribute('data-voice-mic-mode') === picked ? 'true' : 'false');
      item.hidden = !!talks || (item === jarvis && !(v && v.reads));
    });
    // It hangs from 🎤's right edge; on a crowded phone composer 🎤 sits far left, so
    // it slides right until it is back on the screen, as the status bubble does.
    menu.style.right = '';
    menu.hidden = false;
    var left = menu.getBoundingClientRect().left;
    if (left < STATUS_MARGIN) menu.style.right = (left - STATUS_MARGIN) + 'px';
  }

  function closeMenus() {
    document.querySelectorAll('[data-voice-mic-menu]').forEach(function (menu) { menu.hidden = true; });
  }

  // A menu item: Off lets go of the microphone; Jarvis or After replies turns 🎤 on
  // that way, or switches it while it is on. After replies turns 🎧 on too, which reads
  // the replies it listens after (#5628).
  function pickListening(form, mode) {
    var v = current();
    if (mode === 'off') {
      if (v && (v.hears || listeningMode(v))) stopHearing(v);
      // Resting for a press with 🎧 off too (#5003): Off ends voice mode.
      else if (v && v.pressed && !v.reads) off('');
      return;
    }
    if (!v) v = on(form);
    if (!v) return;
    v.carrying = false;
    var after = mode === 'after';
    if (v.hears && v.after === after) return;
    v.after = after;
    v.due = false;
    if (v.mode === 'listening' && !v.endTold) soundMic(v, 330, 'mode picked: ' + mode);
    if (after && !v.reads) {
      if (listeningMode(v)) restoreDraft(v);
      stopListening(v);
      v.hears = true;
      if (!v.captureReady && appAllowsVoice()) openMicrophone(v);
      startReading(v);
      return;
    }
    if (!v.hears) {
      startHearing(v);
      return;
    }
    remember(v);
    if (v.mode === 'speaking' || v.relaying) return;
    restoreDraft(v);
    listen(v.question ? 'question' : working() ? 'turn' : 'answer');
  }

  // 🎤 in voice mode's chat composer. Captured before composer_speech.js sees it,
  // which dictates only in the other forms (#3787). A tap is "talk now": from off,
  // while it waits for "Hey Jarvis" or while it reads, it listens for one message.
  // While it listens, a tap sends what was heard, and the mode picked goes on.
  document.addEventListener('click', function (event) {
    var pressItem = event.target.closest && event.target.closest('[data-voice-press-log]');
    if (pressItem) {
      event.preventDefault();
      event.stopPropagation();
      closeMenus();
      askPressLog();
      return;
    }
    var item = event.target.closest && event.target.closest('[data-voice-mic-mode]');
    if (item) {
      event.preventDefault();
      event.stopPropagation();
      closeMenus();
      pickListening(item.closest('form'), item.getAttribute('data-voice-mic-mode'));
      return;
    }
    var mic = event.target.closest && event.target.closest('[data-voice-mic]');
    if (!mic) {
      if (!(event.target.closest && event.target.closest('[data-voice-mic-menu]'))) closeMenus();
      return;
    }
    if (releasing) return;
    event.preventDefault();
    event.stopPropagation();
    if (longPressed) { longPressed = false; return; }
    closeMenus();
    if (conversation && conversation.tap('mic', mic)) return;
    var v = current();
    if (v) v.carrying = false;
    if (!v) v = on(mic.closest('form'));
    if (!v) return;
    if (paused(v)) {
      if (afterReplies(v)) v.once = '🎤 tapped';
      resumeFromPause(v);
      return;
    }
    // Tapped again while a phrase cut by a tap with 🎧 off is still being
    // transcribed (#4201 review): a new listener would abort it and lose its
    // words. 🎤 turns back on now, and the listener that runs once the phrase is
    // sent (`tapped` in its end) listens for the next message. Once the words are
    // back and with the fast agent (`v.relaying`), a tap does nothing until that hand-over
    // ends: a limit the owner accepted on the #4201 review.
    if (!v.hears && v.doneTap && v.rec && !v.rec.aborted && listeningMode(v)) {
      v.hears = true;
      v.after = false;
      v.once = '🎤 tapped';
      remember(v);
      if (!v.captureReady) openMicrophone(v);
      showMic(v);
      return;
    }
    if (!v.hears) {
      v.after = false;
      v.once = '🎤 tapped';
      startHearing(v);
      return;
    }
    if (v.mode === 'listening') { doneTalking(v); return; }
    if (v.mode === 'speaking') stopSpeaking(v);
    v.once = '🎤 tapped';
    listen(v.question ? 'question' : working() ? 'turn' : 'answer');
  }, true);

  // An AirPods press while it listens (#5003): the message ends, as a 🎤 tap ends
  // it, but 🎤's mode stays what it was: After replies and Jarvis stay,
  // and Off lets go of the microphone at once.
  function pressFinish(v) {
    soundMic(v, 330, 'listening ended: AirPods press');
    clearTimeout(v.sendTimer);
    clearTimeout(v.holdTimer);
    var rec = v.rec;
    var cut = rec && !rec.aborted && (rec.done || rec.cut());
    if (!v.hears) closeMicrophone(v);
    else dropHeld(v, true);
    if (cut || heard(v)) showStatus('Sending…');
    if (cut) { v.doneTap = true; showMic(v); return; }
    if (heard(v)) { finish(v, 'tap'); return; }
    listen(v.question ? 'question' : working() ? 'turn' : 'answer');
  }

  // 🎤 tapped while it listens: done talking.
  function doneTalking(v) {
    // It stops listening at once (#4201): with 🎧 off 🎤 turns off here and the
    // microphone is let go of now; with 🎧 on no sound after the tap is kept for
    // the next phrase.
    if (!v.reads) v.hears = false;
    remember(v);
    soundMic(v, 330, 'listening ended: 🎤 tapped');
    clearTimeout(v.sendTimer);
    clearTimeout(v.holdTimer);
    // A phrase still being said or transcribed is sent once its words are back.
    var rec = v.rec;
    var cut = rec && !rec.aborted && (rec.done || rec.cut());
    if (!v.reads) closeMicrophone(v);
    else dropHeld(v, true);
    if (cut || heard(v)) showStatus('Sending…');
    if (cut) { v.doneTap = true; showMic(v); return; }
    if (heard(v)) { finish(v, 'tap'); return; }
    listen(v.question ? 'question' : working() ? 'turn' : 'answer');
  }

  // 🎧 turns reading aloud on and off; while something is read, a tap only stops it.
  document.addEventListener('click', function (event) {
    var button = event.target.closest && event.target.closest('[data-voice-button]');
    if (!button) return;
    event.preventDefault();
    if (conversation && conversation.tap('button', button)) return;
    var v = current();
    if (v) v.carrying = false;
    if (!v) v = on(button.closest('form'));
    if (!v) return;
    // A 🎧 that may only start or resume (a page whose voice mode is always on):
    // in any state a tap starts reading, or goes on from a rest, and never hushes a
    // reply being read or turns reading off.
    if (button.hasAttribute('data-voice-resume-only')) {
      if (paused(v) || v.mode === 'resting') {
        if (button.closest('[data-family-talk]') && quietNight()) v.once = '🎧 tapped';
        resumeFromPause(v);
      }
      else if (!v.reads) startReading(v);
      return;
    }
    if (paused(v)) { resumeFromPause(v); return; }
    if (v.reads && v.speaking) hush(v);
    else if (v.reads) stopReading(v);
    else startReading(v);
  });

  function resumeFromPause(v) {
    endPause(v);
    if (v.hears && !v.captureReady && appAllowsVoice()) openMicrophone(v);
    resume(v);
  }

  function endPause(v) {
    v.headphonesPaused = false;
    v.appRetrying = false;
    clearTimeout(v.appRetryTimer);
    if (v.carryPaused) { v.carryPaused = false; logCarry(v, 'tapped'); }
    if (v.audio && v.audio.resume) v.audio.resume();
    wakeLock();
  }

  // Keep the mobile keyboard where it is, as the 🎤 button does.
  document.addEventListener('mousedown', function (event) {
    if (event.target.closest && event.target.closest('[data-voice-button], [data-voice-mic-mode], [data-voice-press-log]')) {
      event.preventDefault();
    }
  });

  // The instruction line rides on every send while voice mode is on. Capture on
  // `document` runs before interaction_feedback.js copies the form for a retry.
  // A slash command is left alone: anything after it would become its argument.
  document.addEventListener('htmx:configRequest', function (event) {
    var v = current();
    var detail = event.detail;
    if (!v || !detail || detail.elt !== v.form) return;
    var params = detail.parameters;
    var dressed = dress(v, params && params.message);
    if (!dressed) return;
    detail.voiceAck = dressed.lang;
    params.message = dressed.message;
  }, true);

  // A message going out while voice mode is on: the lines it carries and the language
  // it asks for, or null when it carries none. The side chat's send is no htmx
  // request (#4349), so it asks through `agentdeckVoiceMode.dress` below.
  function dress(v, message) {
    v.sentAt = Date.now();
    v.answerUntil = 0;
    // Sent by hand while heard words wait for the fast agent (#4541): those words
    // went with this send, so later words start a phrase of their own.
    if (listeningMode(v) && heard(v)) {
      v.phrases = [];
      v.toned = '';
      v.doubts = [];
      v.heldFor = '';
      v.unheardWords = false;
      v.base = '';
      v.waitingFor = null;
      clearTimeout(v.sendTimer);
      dropEarly(v, 'not sent: sent by hand meanwhile');
    }
    v.awaiting = true;
    // A send of words just heard, with what was unheard when they ended (#3520).
    var spoken = v.spoken && Date.now() - v.spoken.at < 2000 ? v.spoken : null;
    v.spoken = null;
    if (!v.line) return null;
    if (typeof message !== 'string' || !message.trim() || /^\s*\//.test(message)) return null;
    v.answerLang = (v.always || wordsLanguage(message) || v.lang) === 'fi' && v.lineFi ? 'fi' : 'en';
    var lang = v.answerLang;
    // The 🔊 line and what went unheard matter only while 🎧 reads aloud (#3540).
    var lines = [];
    if (v.reads && v.unheard && ((spoken && spoken.unheard) || unheardNow(v))) {
      var fromSpoken = spoken && spoken.unheard;
      var heardLast = fromSpoken ? spoken.last : v.lastAloud;
      var quoted = heardText(heardLast, fromSpoken ? spoken.cut
        : (v.cutReading ? v.cutHeard : null));
      lines.push(v.unheard.replace('{heard}', function () { return quoted; }));
      // A finished turn's reply still unread is not read after this send (#3771):
      // the agent is told the person did not hear it and says again what they need,
      // so reading it too would say it twice. It stays on screen.
      // Mid-turn, the turns that ended before it are skipped the same way (#5228).
      if (!working() && unreadReply(v)) v.spokenId = lastReply().id;
      else if (working()) skipEnded(v);
    }
    if (v.short && spoken && shortAnswer(message)) lines.push(v.short);
    if (v.reads) lines.push(v.answerLang === 'fi' ? v.lineFi : v.line);
    if (!lines.length) return { message: message, lang: lang };
    return { message: message.replace(/\s+$/, '') + '\n\n' + lines.join('\n\n'), lang: lang };
  }

  // A question-box answer goes back into the agent's running turn, which once carried
  // on in silence (#3876). While 🎧 reads aloud it asks the deck to add the answer's
  // instruction line, and is acknowledged like a message if the chat stays quiet.
  document.addEventListener('htmx:configRequest', function (event) {
    var v = current();
    var detail = event.detail;
    if (!v || !v.reads || !v.line || !detail || !detail.elt) return;
    if (detail.elt.getAttribute('data-agentdeck-action') !== 'interaction') return;
    if (detail.elt.getAttribute('data-interaction-kind') !== 'question') return;
    var params = detail.parameters;
    var decision = params && params.decision;
    if (!params || (typeof decision === 'string' && decision !== 'accept')) return;
    v.answerLang = (v.always || v.lang) === 'fi' && v.lineFi ? 'fi' : 'en';
    params.voice_answer = v.answerLang;
    v.awaiting = true;
    v.fastSay = null;
    detail.voiceAck = v.answerLang;
  }, true);

  // Its action ID is only on the request once action_timing.js has run, on `body`.
  // Each send is acknowledged once, as soon as it goes; a retry reuses its ID.
  document.addEventListener('htmx:configRequest', function (event) {
    var v = current();
    var detail = event.detail;
    var id = detail && detail.voiceAck && detail.parameters && detail.parameters.client_action_id;
    if (v && id) acknowledge(v, id, detail.voiceAck);
  });

  function acknowledge(v, id, lang) {
    if (v.acked.indexOf(id) >= 0) return;
    v.acked.push(id);
    if (v.acked.length > 20) v.acked.shift();
    expectVoice(v, lang, v.fastSay);
  }

  // The side chat's send (side_chat_panel.js) asks here for what its message carries
  // and is acknowledged like any send; a resend with the same action id once (#4349).
  // `misheardName` is here for the tests, which read its cut on real misspellings.
  // `off`, `carry` and `start` are the voice conversation's (#5767): what it ends as it
  // starts, and what goes on in another chat, or in the family's, with 🎧 and 🎤 both on.
  window.agentdeckVoiceMode = {
    quietNight: quietNight,
    untilNight: function () {
      var hours = quietHours();
      return hours && untilMinute(hours[0]) + 50;
    },
    // A conversation starts: nothing this tab carried may start voice again after it (#6348).
    off: function () { stopDictation(); off(''); forget(); },
    carry: function (muted) { bothOn(true, muted); },
    start: function (muted) { bothOn(true, muted); carryOn(); },
    // The kiosk's button on the page around it (#6365): "listen to me now",
    // also in the quiet hours. It never turns listening off.
    listen: function (form) {
      var v = current() || on(form);
      if (!v || v.mode === 'listening') return;
      v.carrying = false;
      if (v.mode === 'speaking') stopSpeaking(v);
      v.once = 'kiosk button';
      if (paused(v) || v.mode === 'resting') resumeFromPause(v);
      else if (!v.hears) startHearing(v);
      else listen(v.question ? 'question' : working() ? 'turn' : 'answer');
    },
    misheardName: function (text) {
      var found = misheardName(text, []);
      return found && found.text;
    },
    dress: function (message, id) {
      var v = current();
      if (!v || !onSide(v)) return message;
      var dressed = dress(v, message);
      if (!dressed) return message;
      if (id) acknowledge(v, id, dressed.lang);
      return dressed.message;
    }
  };

  document.addEventListener('htmx:sseMessage', onSse, true);
  document.addEventListener('htmx:afterSwap', onSwap, true);
  // A web restart (a deploy) forgets which chats have voice mode on, so the deck's own
  // messages lost their voice line until the next phrase (#5009). The page's stream
  // reopens with the new process: say again that voice mode is on. Every stream on the
  // page (top bar, list, chat) opens at once after a restart, so one warm per 5 s.
  var reopenWarmed = 0;
  document.addEventListener('htmx:sseOpen', function () {
    var now = Date.now();
    if (!voice || now - reopenWarmed < 5000) return;
    reopenWarmed = now;
    warmFast(voice);
  });

  // Opening another chat in place ends voice mode there: its microphone, wake lock
  // and replies belong to the chat it was turned on in. It then starts again in the
  // chat opened (#3548). The same event also marks a column mounting beside this
  // chat on a desktop, which leaves it on (#3408).
  document.addEventListener('agentdeck:session-navigation', function () {
    if (voice) current();
    carryOn();
  });
  // `?voice=on`, which the Android app's "Deck chat 🎙" shortcut opens (#4978), starts the
  // voice conversation (#5767), as the owner chose: it hears everything from the first
  // moment. In any other chat voice mode starts here with 🎧 and 🎤 on, through the carry
  // above, and 🎤 listens as it last did in this tab, else for "Hey Jarvis". Both wait for the app's first
  // answer, and for a tap in a browser that will not play without one. The flag leaves the
  // address at once, so a reload after 🎧 was turned off does not turn it back on. Not in a
  // frame held under the deck chat's voice mode, nor on a page with no 🎧, where it would
  // wait in the tab for the next chat opened.
  function askedByAddress() {
    if (heldAbove()) return;
    var query;
    try { query = new URLSearchParams(window.location.search); } catch (e) { return; }
    if (query.get('voice') !== 'on') return;
    query.delete('voice');
    if (!document.querySelector('form [data-voice-button]')) return;
    var rest = query.toString();
    try {
      window.history.replaceState(window.history.state, '',
        window.location.pathname + (rest ? '?' + rest : '') + window.location.hash);
    } catch (e) { /* the address keeps it */ }
    if (!(conversation && conversation.start())) bothOn();
  }
  // `talked`: a conversation goes on as voice mode, so it listens after every reply too. As
  // it started, the conversation let go of what the tab carried (#6103).
  function bothOn(talked, muted) {
    var kept = carried();
    var after = talked || document.querySelector('[data-family-talk]') ||
      (kept && kept.hears && kept.room === false);
    try {
      sessionStorage.setItem(CARRY_KEY, JSON.stringify({
        reads: true, hears: !muted, room: !after, key: ''
      }));
    } catch (e) { /* not stored: nothing starts */ }
  }
  function startUp() {
    if (!heldAbove() && conversation) conversation.takeUp();
    askedByAddress();
    carryOn();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', startUp);
  else startUp();

  // Hidden, it carries on; what the browser will not do there pauses it then.
  document.addEventListener('visibilitychange', function () {
    keepAwake();
    var v = current();
    if (!v) return;
    if (document.hidden) {
      v.lock = null;  // the browser releases it with the page hidden
      // The sentence being spoken may have just begun: give it its whole time.
      if (v.speaking) { progressed(v, v.sentenceChars || 0); watchSpeech(v); }
    } else {
      wakeLock();
    }
  });

  // A phone stops a background tab's scripts altogether: nothing ran meanwhile, so
  // say so when it wakes rather than claim to be listening.
  // Inside the app with headphones it starts again at once (#4904).
  document.addEventListener('freeze', function () {
    if (voice) voice.frozen = true;
    if (voice && app.inApp) console.log('agentdeck-voice-frozen');
  });
  document.addEventListener('resume', function () {
    var v = current();
    if (!v || !v.frozen) return;
    v.frozen = false;
    background(v, 'frozen');
  });
})();
