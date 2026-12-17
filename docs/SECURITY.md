# Security

ReLocate can move your phone's location, so lock it down.

## Pick how private you want it

| Setup | Who can reach it | ChatGPT works? |
|---|---|---|
| **Local only**: Claude Code on the same machine | Nobody over the network | No |
| **Tailscale only**: `tailscale serve`, no tunnel | Only devices signed in to your tailnet, and they still need the secret link | No |
| **Public link**: Cloudflare Tunnel | Anyone who has the secret link | Yes |

For the most isolation, use **Tailscale only** and control it from the app.

## Who can see what

| | They can see |
|---|---|
| ChatGPT or Claude, if you use them | Everything you ask and every answer, including coordinates |
| Cloudflare, if you use a public link | Traffic to your link. It ends TLS at its edge |
| ntfy, if you turn on notifications | Notification text: place names, times, distances. No coordinates |
| The OSRM and Overpass servers, if you drive | The start and end of a drive, and the area around the route. Self-host them to avoid this |
| Apple and the apps on your phone | The simulated location, plus other signals such as your IP address |

A history of changes, including coordinates, is kept on your server in `history.jsonl`, and connected assistants can read it.

If you turn on [verification](VERIFY.md), the server reads the Life360 app's log from your phone while a fake location is on. It keeps the verdict and a distance, not the log or the coordinates.

No ReLocate server exists. There is no account and no analytics.

## Checklist

- Keep the server listening on `127.0.0.1` (it does by default).
- Never open a port on your router for it.
- Set `LOCATION_BENCH_ADDRESS`, so a caller can't point it at another device.
- Limit the phone's developer ports to your server in your Tailscale access controls.
- Keep the `token` file and the pairing record readable only by you (`chmod 600`), and out of git.
- Turn on two-factor login for your Tailscale, GitHub and server accounts.
- Give the server full-disk encryption if you can, and keep it updated.
- Don't paste your link into chats, screenshots or issues.

## If your link leaks

1. Stop the service.
2. Write a new token into the `token` file.
3. Start it again. The old link stops working. Update ChatGPT and your home screen app.

If the pairing record leaks, on the iPhone go to Settings → Privacy & Security → Developer Mode and reset its trusted computers (Settings → General → Transfer or Reset iPhone → Reset → Reset Location & Privacy), then pair again.
