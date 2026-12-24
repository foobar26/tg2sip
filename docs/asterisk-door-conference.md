# Doorbell conference with Asterisk

With a plain ring group (`Dial(A&B)`), the first person to answer gets the visitor and all other phones stop ringing. This page shows an Asterisk dialplan that puts everyone into one conference instead:

- The doorbell rings several Telegram users. Everyone who answers can talk to the visitor and to each other.
- Someone who rejected the call, or hung up too early, can **call the gateway's Telegram account back** and join the visitor.
- The visitor stays connected when all phones have hung up, so calling back leads into the same conversation. The call ends when the visitor hangs up or a time limit is reached.

Asterisk mixes the sound. The picture doesn't go through the conference: with an external camera (`VIDEO_SOURCE_URL` or `VIDEO_SOURCE_CMD`), the gateway sends it to every Telegram call itself, from one shared camera stream.

## Requirements

- Asterisk with `app_confbridge` and `app_originate`. The example was tested with Asterisk 18.10.
- `behaviour.max_calls` in `config/config.yaml` set to at least the number of Telegram users that ring (see the [README](../README.md#operational-notes)).
- For calling back: every user listed in `telegram.inbound_routes`, pointing to the door station's extension:

```yaml
telegram:
  inbound_routes:
    "+4915100000001": "16"
    "+4915100000002": "16"
```

## Example

| Name | Meaning |
|---|---|
| `19` | extension the door station calls when someone rings |
| `16` | extension that calls the door station |
| `from-door` | context of the door station |
| `tg2sip-in` | context of the gateway's SIP peer |
| `SIP/tg2sip`, `SIP/doorbell` | SIP peers of the gateway and the door station |

The example uses `chan_sip`. With `chan_pjsip`, write `PJSIP/` instead of `SIP/`.

### confbridge.conf

```ini
[door_bell]
type=user
marked=yes
quiet=yes

[door_phone]
type=user
end_marked=yes
quiet=yes
```

`end_marked` disconnects the phones when the visitor (the marked user) leaves.

### extensions.conf

```ini
[from-door]
exten => 19,1,Set(ROOM=${EPOCH})
 same => n,Set(GLOBAL(DOORROOM)=${ROOM})
 same => n,Set(CHANNEL(hangup_handler_push)=door-cleanup,s,1)
 ; Call every phone separately; whoever answers goes to door-join.
 same => n,Originate(SIP/+4915100000001@tg2sip,exten,door-join,${ROOM},1,60,a)
 same => n,Originate(SIP/+4915100000002@tg2sip,exten,door-join,${ROOM},1,60,a)
 ; Let the visitor hear ringing until somebody is in the room (60 s at most).
 same => n,Ringing()
 same => n,Set(N=0)
 same => n(wait),GotoIf($[0${CONFBRIDGE_INFO(parties,${ROOM})} > 0]?join)
 same => n,Wait(0.5)
 same => n,Set(N=$[${N} + 1])
 same => n,GotoIf($[${N} < 120]?wait)
 same => n,Hangup()
 same => n(join),Set(TIMEOUT(absolute)=180)
 same => n,ConfBridge(${ROOM},default_bridge,door_bell)
 same => n,Hangup()

[door-join]
exten => _X.,1,ConfBridge(${EXTEN},default_bridge,door_phone)
 same => n,Hangup()

[door-cleanup]
; The visitor's call ended: calls to 16 ring the door station again.
exten => s,1,ExecIf($["${GLOBAL(DOORROOM)}" = "${ROOM}"]?Set(GLOBAL(DOORROOM)=))
 same => n,Return()

[tg2sip-in]
; Join the visitor if there is one, otherwise call the door station.
exten => 16,1,GotoIf($["${GLOBAL(DOORROOM)}" != ""]?join)
 same => n,Dial(SIP/doorbell,30)
 same => n,Hangup()
 same => n(join),Goto(door-join,${GLOBAL(DOORROOM)},1)
```

Load the changes:

```bash
asterisk -rx "dialplan reload"
asterisk -rx "module reload app_confbridge.so"
```

## Calling back

`DOORROOM` holds the visitor's room number for as long as their call lasts. A Telegram user who calls the gateway account reaches extension `16`, which checks it:

| Situation | Result |
|---|---|
| Everyone rejected, the visitor is still waiting (up to 60 s) | The caller is connected to the visitor |
| The caller hung up earlier, others are still talking to the visitor | The caller is back in the conversation |
| Everyone hung up, the visitor is still connected | The caller is connected to the visitor again |
| The visitor's call has ended | The door station is called as usual |

## Ending the call with the last phone

To disconnect the visitor as soon as the last phone hangs up, replace `door-join`. Calling back then only works while somebody else is still in the conversation, or before anyone has answered. If the first person hangs up while others are still ringing, the visitor's call ends as well. This needs `ConfKick` (check with `asterisk -rx "core show application ConfKick"`).

```ini
[door-join]
exten => _X.,1,Set(ROOM=${EXTEN})
 same => n,ConfBridge(${ROOM},default_bridge,door_phone)
 same => n,Hangup()

exten => h,1,GotoIf($[0${CONFBRIDGE_INFO(parties,${ROOM})} = 1]?alone:end)
 same => n(alone),ConfKick(${ROOM},all)
 same => n(end),NoOp()
```

## Adding other phones

Other SIP phones, such as an indoor station, can ring and join as well. Add a line for each one next to the other `Originate` lines:

```ini
 same => n,Originate(SIP/indoor,exten,door-join,${ROOM},1,60,ac(${CALLERID(num)})n(${CALLERID(name)}))
```

Calls placed with `Originate` arrive as "Anonymous" by default. The options `c()` and `n()` pass on the door station's number and name, for phones that show them or react to them. The conference carries sound only, so a phone needs its own source for the picture.

## Good to know

- Phones that haven't answered keep ringing for up to 60 seconds, even if the visitor has left. They can still join a running conversation.
- After the last phone hangs up, the visitor hears silence until someone calls back.
- `TIMEOUT(absolute)` ends the visitor's call 180 seconds after the first person answered, even during a conversation. Raise it for longer conversations or more time to call back.
- The example handles one door station. If it rings again during a call, the newer visitor takes over `DOORROOM`, and calling back reaches that one.
- Each answered video call runs its own software encoder, so CPU use grows with the number of phones.
- Asterisk may log `translate` notices about lost frames during a conference, because mixing converts every participant's audio. A few of them are harmless.
- `No participants found in conference bridge` in the log is harmless too: the last phone left at the same moment as the visitor.
