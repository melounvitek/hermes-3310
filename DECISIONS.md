# Decisions

Why the phone line works the way it does. Each entry: the decision and the reason. The plugin replaced an
earlier standalone bridge that talked to Hermes over its HTTP API; some decisions date from that bridge.

## Own bridge instead of a hosted voice platform (2026-10-12)
Vapi, Retell, Patter, ElevenLabs Agents and similar platforms must reach Hermes from the internet. The host has
no public inbound access. Our own bridge also reuses a Czech speech pipeline (Whisper, Piper) and the "working"
beeps.

## Not the hermes-voip community plugin (2026-10-12)
It needed Python 3.13+ while Hermes ran on 3.11, required encrypted SIP that not every Czech provider offers,
and its offline voice has no Czech.

## Asterisk in Docker, registering outbound to the SIP provider (2026-10-12)
Asterisk logs in to the provider like a desk phone and keeps the registration alive, so incoming calls arrive
over that connection. No public IP, port forward or tunnel is needed. Asterisk handles SIP, NAT and codecs; the
plugin only gets raw audio over AudioSocket. Asterisk cannot live inside a Hermes plugin, so it stays a separate
container set up by an install script.

## Odorik.cz as the SIP provider (2026-10-12)
Chosen because it was the one provider checked properly: Czech, its docs cover Asterisk registering to
sip.odorik.cz without a public IP, a regional landline number for 20 CZK once, free incoming calls, about 30 CZK a
month minimum spend. Nothing Odorik-specific is required.
Any provider works if it allows your own SIP device or software (username and password registration), gives a
public number for incoming calls and supports G.711. Avoid providers that require a fixed public IP for a PBX.
Axfone, VOIPEX, WMS and Savvy document plain registration (checked 2026-10-27, not tested).

## PIN on every incoming call, plus a caller allow-list
Caller ID can be spoofed and the line gives full access to Hermes. The PIN is entered on the keypad (DTMF, ending
with #), or said (see the spoken PIN below), and checked inside the adapter before any speech goes to Hermes's
speech recognition, so an unauthenticated call never reaches Hermes. Calls from Hermes go only to the user's own number, which is fixed in the config; the remaining
risk there is who picks up (an unlocked phone, voicemail, forwarding), so those calls ask for the PIN too.

## Prefer Thinny's local TinyASR for the spoken PIN
On 160 synthetic 4- and 6-digit PINs (one Czech Piper voice, not real callers), TinyASR heard 136 exactly
versus 114 with Whisper base. The result depended on the input timing: prepend 320 ms of silence, push the
whole resampled clip, finish, then read the words. Keep the model warm but give each attempt its own decoder.
Use Thinny's installed WASM and models directly: the configured Hermes speech provider or command could send
the PIN off the machine. Keep Whisper as the local fallback and the keypad available with neither model.

## Spoken PIN: optional, recognised locally with Whisper base (2026-11-05)
Typing the PIN on every call is tedious, so it may also be said (`spoken_pin`, off by default). It is the whole
PIN, so anyone in earshot can reuse it; no voice biometrics. faster-whisper on this machine recognises it and
the adapter compares it, so its audio never leaves the host, reaches Hermes or is logged. On 50 synthetic
4-digit PINs (one Piper voice over 8 kHz a-law, not real callers) base got 82 to 84% in 1.5 to 2 s (6 to 10 s
under full CPU load), tiny 66 to 70%, small no better than base in 4 to 5 s, large-v3-turbo 98% in 20 to 25 s.
Beam search, the digit words as the prompt and matching a misheard word to the closest digit word helped most.
The model stays loaded (about 250 MB in the gateway after a few calls): loading it for each call saved nothing,
as the process kept the memory the model freed, and made each spoken PIN a second slower. The digit words are
Czech, so the spoken PIN is Czech only.

## Czech is a hard requirement
Speech recognition language, a Czech Piper voice (cs_CZ-jirka) and a spoken-style Czech prompt. All of it is
configuration, not code, so other languages work the same way, except the spoken PIN's Czech digit words.

## OpenAI gpt-transcribe for speech recognition (October 2026)
On 14 real phone sentences local Whisper turbo got about half right in 9 to 26 s; gpt-transcribe got about 12
right in under 1.5 s. A local fallback never ran in 577 utterances, so it is optional (saves 0.6 to 1.5 GB RAM).

## Keypad * stops the turn; talking over the reply interrupts it
Spoken stop words were too short for voice detection and waited seconds for transcription. DTMF bypasses both
and a cough cannot trigger it. Talking over a running turn stops it and becomes the next question.

## A Hermes plugin instead of the standalone bridge (2026-10-27)
To share the phone line with other people with a simple install. A platform adapter runs inside the gateway
instead of talking to Hermes over its HTTP API, so session and auth workarounds go away, settings live in normal
Hermes config and secrets, and installing is one step plus the Asterisk container.

## Speak sentence by sentence while the reply is generated
A plugin that only got the whole reply would leave the caller in silence for seconds on longer answers. Hermes
has a streaming speech contract for voice adapters; Piper is not a built-in streaming provider there, so the
plugin adds it as a TTS provider with raw PCM output (`piper_stream`).

## The adapter stops the turn itself before asking the next question
Hermes's own handling of a message that arrives while a turn runs depends on a global setting, and it queues
instead of interrupting while subagents run. So talking over a reply first only pauses Hermes; once the speech is
understood, noise lets it go on, and real speech makes the adapter stop the turn (`/stop`) and only then send
the new question, and reply audio is tied to the utterance it answers, so a stopped turn that
keeps producing audio is never heard.

## Calls from Hermes through Asterisk call files
To start a call, the plugin drops a call file into a private folder that Asterisk watches. That needs no network
port, no extra password and no Docker access for the gateway, unlike Asterisk's manager interface or
`docker exec`. The caller ID goes into each call file, so changing it needs no Asterisk reinstall. A message the
user did not hear is kept for a day and said on their next call.

## Settings in the Hermes Desktop
Secrets are fields of the plugin's card on the Messaging page, the rest is the plugin's settings page, so a user
does not have to edit files. Only what must match the Asterisk container (ports and folders) stays in
`config.yaml`.

## Command approvals on the keypad, on a spoken description (2026-11-19)
Calls used to refuse every approval, so whatever smart approval escalates (posting a Slack message from
`execute_code`) could not be done from a call. Now the call says what the command does and the caller presses 1
(once) or 2. Only keys answer: a transcript can be wrong or carry someone else's words, and Hermes would take a
bare "yes" as an answer, so transcripts may not control the gateway at all. A call cannot show the command, so
this departs from Hermes's rule that nobody approves a command they could not read: the caller approves one
sentence from the auxiliary model (in their language) plus the web addresses written in the command, which the
model cannot leave out. Hence approve once only, keys only after the whole prompt was heard, and no description
means refused. A refusal by the safety check can still be overridden once, as in Hermes, after a warning. Two
minutes for a key, as a call is shorter than Hermes's five-minute wait; the keys are repeated every 30 s so the
silence does not sound like a dropped call. On by default (`approvals: deny` turns it off).

## Optional private PBX, not a shared gateway
Sharing a SIP registration must not mean sharing a Hermes account, PIN, approvals, messages or access to
Asterisk. The broker owns the routing table, outbound limits and call files. It authenticates one outbound TLS
WebSocket per instance and only maps media within that connection. A new session gets no old calls. Gateways
check callers again and run the same call logic as standalone. The PBX is trusted with audio and keypad tones;
its unauthenticated AudioSocket must stay inside an isolated private network namespace. Thinny can provision
this setup but needs no telephony code. See [Shared PBX](SHARED_PBX.md).

## Shared caller numbers: choose by keypad before the gateway PIN
When one mobile belongs to several gateways, only the broker knows which choices that caller is allowed to
hear. It renders a Czech menu locally at startup and consumes one key before sending anything to a gateway.
Configured IDs, not currently connected sessions, determine the keys: an outage must never silently select a
different instance. A call placed by a gateway already has an owner, so even a shared destination skips the menu.
