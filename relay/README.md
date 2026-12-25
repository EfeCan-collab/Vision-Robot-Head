# Robot Head relay (Cloudflare, free plan)

Lets the phone app reach your robot from anywhere, without Tailscale or open
ports. The robot keeps one outgoing connection to its own Durable Object;
phones open `https://robothead-relay.<you>.workers.dev/r/<robot id>/`.
Accounts, the Claude API key and the conversation stay on the robot. The
relay only passes messages through and stores a hash of the robot's secret.

* Placed in eastern Europe (`locationHint: "eeur"`), so from Turkey it adds
  only a few tens of milliseconds. Replies stream, so words show up at once.
* Free plan: 100,000 requests a day; WebSocket messages from the robot count
  1 per 20, so a normal day of chatting uses a small fraction.

## Deploy (once)

On your computer (needs Node.js):

```bash
cd relay
npm install
npx wrangler login      # opens the browser; sign in to your free Cloudflare account
npx wrangler deploy     # prints https://robothead-relay.<you>.workers.dev
```

Or run the **Deploy relay** GitHub Action with the secrets
`CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID`.

Then put the printed address in the robot's `config.json`
(`"relay": {"url": "https://robothead-relay.<you>.workers.dev"}`) or in the
desktop app's settings. The robot prints its phone link at startup.

## Test locally

`npm run dev` and `python software/tests/test_relay_e2e.py`.
