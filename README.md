# Bourbon Drop Alert

Watches every Fred Meyer and QFC in King, Pierce and Snohomish counties for allocated bourbons and alerts you the moment one shows as in stock online, at grocery shelf price. Alerts can go out as:
- **Text messages** to you and James
- **Phone push notifications** through the free ntfy app

There's also a **web app** you can keep on your home screen. It shows what's in stock right now, recent finds and what's being watched, and you can share it with James.

Everything runs for free on GitHub once an hour, with nothing on your computer. Texts cost about a penny or two each, depending on the service.

**Watching (27):** Stagg Jr., Weller 12, Full Proof, Single Barrel, C.Y.P.B., Antique 107 and Special Reserve, Blanton's Gold and Original, E.H. Taylor Small Batch, Single Barrel and Barrel Proof, Eagle Rare 12, Elmer T. Lee, Rock Hill Farms, Elijah Craig 18 and Barrel Proof, Larceny Barrel Proof, Old Forester Birthday, Four Roses Limited Edition, Russell's Reserve 13, Michter's 10, and the Buffalo Trace Antique Collection (George T. Stagg, William Larue Weller, Eagle Rare 17, Sazerac 18, Thomas H. Handy). Edit the list in `config.json`.

---

## Setup

### 1. Kroger developer key (required)
Fred Meyer and QFC are Kroger stores.
1. Go to **developer.kroger.com**, create an account, then **Manage → Apps → Register**.
2. Set the environment to **Production** (not Certification), check **Products**, and enter `http://localhost` as the redirect URI (it isn't used).
3. Copy the **Client ID** and **Client Secret**.

### 2. Put it on GitHub (required)
1. Create a **private** repository and add all these files, including the hidden `.github` folder. (GitHub Desktop is easiest; the web uploader can skip dot-folders. You can also create each file with **Add file → Create new file**, typing the full path, like `.github/workflows/check.yml`.)
2. Go to **Settings → Actions → General → Workflow permissions** and choose **Read and write permissions**.
3. Add your secrets under **Settings → Secrets and variables → Actions → New repository secret**. Start with `KROGER_CLIENT_ID` and `KROGER_CLIENT_SECRET`, then add the ones for the alerts you want (below).

### 3. Choose your alerts (use one or both)

**Text messages (for you and James)**
- Add a secret `ALERT_PHONES` with both numbers, comma-separated, e.g. `+12065551234,+12065559876`.
- Then pick a texting service:
  - **Textbelt (simplest):** buy a key at textbelt.com. You prepay for a pack of texts; there's no account or phone number to register. Add it as the secret `TEXTBELT_KEY`.
  - **Twilio (cheaper per text, more setup):** about $2.15/month for a toll-free number plus about 1–1.5¢ per text. US carriers require the number to be verified first, and Twilio's verification asks for a business tax ID (EIN). Add the secrets `TWILIO_SID`, `TWILIO_TOKEN` and `TWILIO_FROM` (your Twilio number, like `+18445551234`).

**Phone push notifications (free)**
- Install **ntfy** from the App Store or Google Play and subscribe to a hard-to-guess topic, like `joe-bourbon-7k2q9x`.
- Add that topic as the secret `NTFY_TOPIC`. James can subscribe to the same topic in his ntfy app.

### 4. The web app (optional, free on Netlify)
1. At **app.netlify.com**, choose **Add new site → Deploy manually** and drag in any folder; the `web` folder works. That creates the site, and the tracker replaces its contents on every run.
2. Under **Site configuration**, copy the **Site ID**. Add it as the secret `NETLIFY_SITE_ID`. You can rename the site to something like `joe-bourbon-drops`.
3. Under **User settings → Applications → Personal access tokens**, create a token and add it as the secret `NETLIFY_AUTH_TOKEN`.
4. Open the site on your phone and choose **Share → Add to Home Screen**. Send James the link, and he can do the same.

The page is public to anyone who has the link, but it only shows bottles and stores, nothing personal.

### 5. Test it
In the **Actions** tab, open **Bourbon Drop Check → Run workflow** and pick a mode:
- `test-alert`: sends a test text and/or push to everyone signed up.
- `list-stores`: the log lists every store being watched.
- `normal`: a real check. It also publishes the web app. The log's "Tracking" line shows which bottles it found in Kroger's catalog.

After that, it runs on its own every hour.

---

## Good to know
- **One alert per drop.** If a bottle stays in stock, you get a reminder at most every 12 hours. If it sells out and comes back, you're alerted right away.
- **The stock data is the stores' own online data,** the same as what fredmeyer.com shows. It can lag the shelf, and "Low" often means one or two bottles, so call ahead or move fast.
- **Some liquor items may not list stock online.** If a bottle never appears in the log's "Tracking" line, the store's site isn't listing it, and this tool can't see it either.
- **Checking more often:** change the cron line in `.github/workflows/check.yml` to `"7,37 * * * *"` for every 30 minutes. That can use up most of a private repo's 2,000 free GitHub minutes a month.
- **Costco isn't included.** costco.com doesn't show liquor stock for individual warehouses, so there's no online signal to watch.

## Safeway, Albertsons and Haggen
These three share one Albertsons Companies website platform. It has no public API and blocks automated checks from servers like GitHub's, so this tracker can't watch them reliably. The checker in `tracker.py` stays off (`"enabled": false`).

The practical option is a page-watcher browser extension such as **Distill** (distill.io), running in your own Chrome. Pick your Safeway store on safeway.com, open a bottle's product page, and have Distill alert you when the availability text changes. The free plan covers about 20 pages checked from your computer, with phone push alerts. It only checks while your computer is on and Chrome is open.
