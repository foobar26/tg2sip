# SIP video for incoming calls

The gateway forwards incoming H.264 video to Telegram and bridges audio in both directions. A SIP intercom can supply video directly without a separate camera URL. The gateway handles one call at a time.

## Configuration

After [setting up the gateway](../README.md#setup), edit the existing `video` block in `config/config.yaml`. For an installed image with SIP video support, run `docker compose restart gateway` after saving the file. The configuration is mounted from the host.

```yaml
video:
  source: sip
  rtp_port: 4200
  width: 640
  height: 480
  fps: 15
```

Use a positive frame rate and positive even dimensions. Choose an even UDP port from 1024 through 65534. Reserve the next port for RTCP. Neither port may overlap `sip.rtp_port_range`. FFmpeg listens on IPv4 wildcard sockets. Limit both UDP ports to trusted media sources, especially with Docker host networking. The SIP signaling bind address does not restrict these sockets.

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

After five seconds without a decoded frame, the gateway logs a warning once. It logs recovery when frames resume. It keeps the audio call active without starting another Telegram call or switching to an external camera.

## Verify a call

1. Check SIP registration with `docker compose logs --tail 50 gateway`. For a fixed Telegram recipient, use a short SIP destination such as `1002`. Longer numeric destinations, phone numbers and usernames can override the default route.
2. Call from a trusted SIP endpoint with H.264 and PCMA. Answer in Telegram and check moving video and speech in both directions.
3. Hang up, repeat with audio only, then make another video call to check port reuse.

If a compatible offer produces a voice call, check that both UDP ports are free and the container can inspect FFmpeg sockets through Linux `/proc`. If Telegram receives no frames, verify the advertised IPv4 address and the media path from the SIP sender. Restrict the ports to trusted sources throughout the call.
