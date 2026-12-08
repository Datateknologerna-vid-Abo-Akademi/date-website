# News

## Purpose
Publish and organize news articles that appear on the home page and `/news/` listing.

![Lägg till nyhet on the news list](images/news-add.png)

*Lägg till nyhet opens a blank post form. The search and filter controls beside it narrow the list.*

## Categories
1. Visit **News > Categories** to add or rename sections, for example a recurring theme or a season.
2. Fields:
   - **Namn**: public label.
   - **Slug**: used in `/news/<slug>/` category URLs. It fills in from the name while you create the category; keep it lowercase and unique. Renaming a category does not change the slug of an existing one.

![The category list](images/news-categories.png)

*Add a category for each recurring section. The slug is set on the category form.*

## Create a News Post
1. Open **News › Posts**.
2. Click **Add post**.
3. Complete the form:
   - **Titel**: the headline. If your site has more than one language, fill the translated tabs as well.
   - **Glanseffekt på titeln**: tick to show the headline with the gold shine on the home page, in the `/news/` list and on the article page. Leave it unticked for ordinary posts, because the effect only stands out when few posts use it. The checkbox only appears on sites that have the effect styled, and it is best saved for a few big posts.
   - **Kategori**: optional; un-categorized posts show on the home page by default.
   - **Innehåll**: the body text, with a toolbar for images, links and embeds.
   - **Published time**: set the date and time when the post should become visible. Leave empty to keep it hidden as a draft; pick a future time to schedule publication.
   - **Slug**: fills in from the title while you create the post. Keep it short and readable; leave it as suggested unless you need a specific URL. The suggestion is not applied when editing an existing post, so its public URL stays stable.
4. Save to publish, or to leave it scheduled. The created and modified times update on their own.

![The publication time field](images/news-publication.png)

*Set when the post appears. Empty keeps it hidden.*

![The slug field](images/news-slug.png)

*On a new post the slug fills in from the title. On an existing post it is already set, and changing it breaks links that were shared.*

## Editing Existing Posts
- Use the list filters (by author and date) to find posts.
- Click a row, adjust content, and save. The `Modifierad` timestamp updates so you can track revisions.

## What visitors see

![A published news post on the site](images/news-public.png)

*A published post on the site: the headline, the date and author, and the body.*

- `/news/` shows a paginated feed (10 posts per page) of published, un-categorized posts sorted by most recent.
- `/news/<category>/` limits the feed to one category.
- `/news/articles/<slug>/` renders an uncategorized post. Categorized posts must be opened via `/news/<category>/<slug>/`. Changing the slug later will break whichever URL applies, so avoid edits once a link has been shared.

## Tips
- Some associations highlight one category on the front page. Ask the board which one, and use it for the posts that should stand out.
- Use descriptive slugs (e.g., `styrelseval-2024`) to keep permalinks readable.
- The author you pick in the form is shown with the post.
- If your site has more than one language, preview the post in Swedish and in one translation after saving.
