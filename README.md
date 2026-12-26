# NSE All-Stock Tactical Value & Sector Rotation Engine — Weekend Edition v3

Automated zero-server NSE equity scanner and weekend decision dashboard combining **9 classic investing & valuation books** with **Z-Score Weekly Nifty Sector Rotation (RRG)** across all ~2,250+ active NSE EQ stocks.

## Repository Structure

```text
├── .github/
│   └── workflows/
│       └── weekly-scan.yml   # Runs every Friday at 6:00 PM IST + Manual Run button
├── data/
│   └── rankings.json         # Live v3 scored output committed automatically by GitHub Actions
├── index.html                # Zero-build Cloudflare Pages dashboard (Weekend Edition v3)
├── requirements.txt          # Python dependencies for GitHub Actions runner
├── scanner.py                # Audited v3 9-Book + Dual-Track + Z-Score RRG NSE scanner
├── .gitignore
└── README.md
```

---

## Step-by-Step Browser Deployment (No Local Setup Needed)

### Step 1: Create Your GitHub Repository
1. Go to [github.com/new](https://github.com/new).
2. Name the repository `nse-tactical-scanner`.
3. Select **Public** (gives free GitHub Actions minutes) and click **Create repository**.

### Step 2: Upload Extracted Files from This ZIP
1. Extract `nse-tactical-scanner-v3.zip` on your computer.
2. In your new GitHub repository, click **uploading an existing file** (or **Add file → Upload files**).
3. Select and drag **all extracted files and folders** (`index.html`, `scanner.py`, `requirements.txt`, `README.md`, `.gitignore`, `data/`, and `.github/`) into the GitHub upload box, then click **Commit changes**.
   * **Important OS Hidden-Folder Tip:** Because `.github` starts with a dot, macOS Finder and Windows File Explorer sometimes hide it by default:
     * **On Mac:** Press **`Cmd + Shift + .`** inside Finder before selecting all files so `.github` is visible and included.
     * **On Windows:** In File Explorer, click **View → Show → Hidden items** so `.github` is visible.
     * *Quick Verification:* After committing, verify you see `.github/workflows` at the top of your GitHub repo file list.

### Step 3: Run Your First Full NSE Scan
1. Click the **Actions** tab at the top of your GitHub repository.
2. Click **Weekly NSE All-Stock Tactical Scan (v3)** on the left sidebar.
3. Click **Run workflow → Run workflow**.
4. In ~4–5 minutes, GitHub will scan all active NSE equities, compute the 12-sector RRG, run the 9-Book forensic & DCF audit, and commit a fresh `data/rankings.json`.
   * *Automatic Schedule:* Every **Friday at 6:00 PM IST** (`cron: "30 12 * * 5"`), this workflow runs automatically so your weekend dashboard is ready whenever you open it on Saturday or Sunday.

### Step 4: Host Free on Cloudflare Pages
1. Log in to [dash.cloudflare.com](https://dash.cloudflare.com) → **Workers & Pages → Create → Pages → Connect to Git**.
2. Select your `nse-tactical-scanner` GitHub repository.
3. Under **Build settings**:
   * **Framework preset:** `None`
   * **Build command:** *(leave empty)*
   * **Build output directory:** `/`
4. Click **Save and Deploy**. Cloudflare will give you a live `https://...pages.dev` URL that automatically updates every Friday evening whenever GitHub Actions pushes new rankings.
