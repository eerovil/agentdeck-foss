package net.agentdeck.app

/**
 * Whether the service may hold Android's microphone type, which is what lets the
 * page keep recording in the background (Android 11+ gives a background app
 * silence without it). Only with `RECORD_AUDIO` granted, and only while the
 * notification saying the app may use the microphone can be seen: with the app's
 * notifications or its channel turned off, background recording stops rather than
 * run unseen.
 */
fun micTypeAllowed(recordGranted: Boolean, notesVisible: Boolean): Boolean = recordGranted && notesVisible
