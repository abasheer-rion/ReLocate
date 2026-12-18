# When the location drops

ReLocate watches its own connection. If the phone stops answering, you get a push alert that says why, and the server keeps trying to reconnect. When the phone answers again, the fake location is put back by itself and you get a second alert.

## What the alerts mean

| Alert | What happened | What to do |
|---|---|---|
| Fake location DROPPED | The connection to the phone ended. Your real location may show. | Read the reason in the alert. Usually nothing else: it reconnects by itself. |
| Still not connected | It has been down for another 30 minutes. | Fix the reason in the alert. |
| Fake location is back | It reconnected. | Nothing. |
| Your location looks WRONG | Life360 (if you set up the check) reported a place far from where you should be, twice in a row. | Check Maps. Ask your assistant to run troubleshoot. |
| Couldn't confirm turn-off | The turn-off was sent but the phone could not be reached to confirm it. | Join Wi-Fi. It retries by itself. |
| ReLocate updated | A new version started. A running location is re-applied in a few seconds. | Nothing. |

## The two usual causes

- **The phone went onto cellular.** iPhones only accept a new developer connection on Wi-Fi. A session that was already running often survives, but not always. Join Wi-Fi and it reconnects.
- **Tailscale on the phone went offline.** Open the Tailscale app. Do not force-quit it. Check the phone has signal or Wi-Fi.

## Ask your assistant

If ChatGPT or Claude is connected, these tools answer most questions:

- `troubleshoot` checks every part and says what to do. It changes nothing.
- `alerts` lists every push alert the server sent, with the full text.
- `uptime` shows when the location was held and when it was down.
- `history` shows every change, including ones made from the app or a schedule.
- `whats_new` lists what changed in the latest version.

The app's Health page shows the same information.

## Logs on the server

In the state folder (`~/.local/state/location-bench-mcp` by default): `helper.log` is dated and says why each connection ended, `uptime.jsonl` is the up and down record, `history.jsonl` is everything that happened.

## Updating

Pull the new code and restart the service. A running location is handed to the new version automatically, and you get an alert.

```sh
git pull
systemctl --user restart relocate     # or the name you gave --name
```
