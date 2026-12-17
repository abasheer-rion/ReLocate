# Tests to run on your phone

The same list is in the app under **Tests**. Do them in order. Each takes a few minutes, except the overnight one.

| Test | When | Do this | It passes if |
|---|---|---|---|
| 1. Can it reach my phone? | Home, Wi-Fi | Unlock, Tailscale on, tap **Check** | It says Ready |
| 2. Set and undo | Home, Wi-Fi | Set a far-away place for 1 hour, open Maps, then turn it off | The dot jumps away, then comes back |
| 3. Wi-Fi to cellular | Able to leave Wi-Fi | Set a place, turn Wi-Fi off, leave Tailscale on, wait 10 minutes | Maps still shows the fake spot |
| 4. Cellular to another Wi-Fi | Near a second network | With it still on, join the other Wi-Fi and wait 2 minutes | Maps still shows the fake spot |
| 5. Move on cellular | Cellular, already on | Set a different place | The dot moves without going back on Wi-Fi |
| 6. Turn off on cellular | Cellular, already on | Turn it off, reopen Maps | Real location is back. If not, join Wi-Fi and retry |
| 7. Short drive | Already on | Drive to somewhere 2 miles away | The dot follows roads and you get an Arrived notification |
| 8. Scheduled day | Already on | Ask: "keep me here 5 minutes, then drive me 1 mile away and stay 5 minutes" | Driving and Arrived notifications come without you touching anything |
| 9. Long stay | Overnight, charging | Set a place for 13 hours | Still there in the morning, or you got a DROPPED notification |
| 10. Phone restart | Home | With it on, restart the iPhone and unlock it | Real location is back |

Stop if a test fails, turn the fake location off and check Maps before trying again.

## Automated tests

No phone needed:

```sh
python3 -B -m unittest discover -v -s mcp
```
