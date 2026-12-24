# SIP video for incoming calls

The gateway forwards incoming H.264 video to Telegram and bridges audio in both directions. A SIP intercom can supply video directly without a separate camera URL. The gateway handles one call at a time unless `behaviour.max_calls` is raised.

## Configuration

After [setting up the gateway](../README.md#setup), edit the existing `video` block in `config/config.yaml`. For an installed image with SIP video support, run `docker compose restart gateway` after saving the file. The configuration is mounted from the host.

```yaml
video:
  source: sip
  rtp_port_range: [4200, 4299]
  width: 640
  height: 480
  fps: 15
```

Use a positive frame rate and positive even dimensions. Like `sip.rtp_port_range`, the video range has an even start and an inclusive upper limit. Keep it separate from audio and within UDP ports 1024–65535. Only complete pairs are used. The default provides 50 pairs, from 4200/4201 through 4298/4299. Replace the former `video.rtp_port` setting with `video.rtp_port_range`.

Each video call gets the next available pair. The SIP answer advertises the even RTP port and RTCP uses the following port. The gateway skips occupied pairs, waits at least 30 seconds after release before reuse and checks for residual traffic. If no pair is available during setup, the call continues with audio.

FFmpeg listens on IPv4 wildcard sockets. Allow the full video range only from trusted media sources, especially with Docker host networking. The SIP signaling bind address does not restrict these sockets. Port rotation reduces cross-call interference but cannot authenticate a sender or exclude traffic that resumes after a port has been reused.

The receiver supports an initial IPv4 RTP/AVP offer with H.264/90000, dynamic payload 96–127 and packetization mode 0 or 1. The lab exercised both modes. Encrypted media, IPv6 video, mid-call video upgrades and NAT traversal are outside this baseline.

## Call behavior

Set `video.source` to `sip` to receive video from the initial SIP offer. This setting ignores external camera variables in both directions. Calls initiated from Telegram carry audio only in this mode.

Omit `video.source` or set it to `external` for the original camera behavior. The configured `VIDEO_SOURCE_CMD` takes precedence over `VIDEO_SOURCE_URL`. With neither set, calls remain audio-only. Source names are case-insensitive. Unknown values stop startup with a configuration error.

| Incoming offer in SIP mode | Expected result |
| --- | --- |
| Compatible video the caller can send, receiver ready | Request a Telegram video call. Answer the SIP video section as receive-only. |
| Audio only, disabled video, inactive or receive-only video | Request a Telegram voice call. Keep usable audio. |
| Unsupported video or receiver setup failure | Decline the video section with port zero if present. Continue with compatible audio. |
| Video stops after answer | Keep audio connected. Log the video failure and release the receiver on teardown. |
| Re-INVITE or UPDATE with SDP during the call | Answer with the video section disabled (port zero). The sender stops video and the call continues with audio only. |

After five seconds without a decoded frame, the gateway logs a warning once. It logs recovery when frames resume. It keeps the audio call active without starting another Telegram call or switching to an external camera.

## Verify a call

1. Check SIP registration with `docker compose logs --tail 50 gateway`. For a fixed Telegram recipient, use a short SIP destination such as `1002`. Longer numeric destinations, phone numbers and usernames can override the default route.
2. Call from a trusted SIP endpoint with H.264 and PCMA. Answer in Telegram and check moving video and speech in both directions.
3. Hang up, repeat with audio only, then make another video call to check port reuse.

Only the initial offer is handled. If video stops partway through a call, check whether the PBX sent a re-INVITE, for example for session timers or a direct-media change. Disable those for the gateway's SIP peer to keep video for the whole call.

If a compatible offer produces a voice call, check that a UDP pair is available and the container can inspect FFmpeg sockets through Linux `/proc`. If Telegram receives no frames, verify the advertised IPv4 address and port and the media path from the SIP sender.
