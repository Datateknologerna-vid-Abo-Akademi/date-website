# Ads

## Purpose
The Ads app controls the rotating banner graphics on the public front page. Each entry links a banner image to an optional company landing page.

## Access
1. Sign in to the Django admin (`/admin`).
2. Go to **Ads › Ad urls** (`/admin/ads/adurl/`). The list shows every banner and the link it clicks through to.

## Add a New Banner

![The add banner button](images/ads-add.png)

*Add ad url opens a blank banner row.*

1. Click **Add ad url**.
2. Fill in the fields:
   - **Ad url**: the direct link to the hosted banner asset (PNG/JPG/GIF). Use a full HTTPS address of an image that is already online.
   - **Company url**: where visitors should land when they click the banner. Leave blank if the banner is purely decorative.
3. Click **Save**. The banner is live immediately.

![The partner logos block on the public front page](images/ads1.png)

*The partner logos block on the public front page.*
## Update or Hide an Existing Banner
1. Click the banner entry from the list.
2. Replace the **Ad url** or **Company url** as needed.
3. Click **Save**. Use **Delete** if the campaign is over.

## Tips
- Keep banner dimensions consistent with the existing creatives to avoid layout jumps.
- Always test the company URL in a new browser tab before saving.
- Remove stale campaigns promptly; the home page simply cycles through whatever records exist.

<img alt="ads.png" src="images/ads.png" width="900"/>
