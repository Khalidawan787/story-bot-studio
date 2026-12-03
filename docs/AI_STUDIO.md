# AI Studio: SEO Expert, Thumbnail Studio, Competitors

Three dashboard tabs, per channel (pick the channel at the top). Code:
`src/ai_studio.py`; results are kept in the `ai_studio` table. Every AI step
runs as a background job (see Jobs), so refresh the tab when it is done.

## SEO Expert

- **Run SEO audit**: reads the channel's last 30 uploads (views, tags) and the
  competitors' best recent videos, then gives a score, strengths, problems with
  their fix, keywords (with search intent), title formulas and 8 next topics with
  a first-line hook. **Add to topics** writes that script into the channel's
  topic bank.
- **Load my videos → pick a video → Optimize this video**: three title options,
  a new description (source and credit lines are always kept), tags under
  YouTube's limit and three hashtags, with the reason for each change.
  **Apply on YouTube** changes only the ticked parts (title / tags / description).

## Thumbnail Studio

Cards in the channel's own designed style (doodle, mystery, future), drawn from
the video's title and an optional design direction. **Redraw with my text**
keeps the picture and changes the headline (no new AI picture). **Set on YouTube**
refuses a card whose shape does not fit the video or that fails the thumbnail
check, and stores it for the thumbnail check (`thumbnail_memory`). Each design
uses one picture from the free Cloudflare allowance.

## Competitors

Add competitor channel links, then **Analyse hooks**: from their best videos of
the last 30 days (views per day against their usual, title, the start of the
description, tags) the analyst gives the hook patterns and why they work, title
formulas, thumbnail text styles, gaps nobody covers, what underperforms, and
original hooks and titles for us. Nothing of theirs is copied, and the hooks
must be true (speculation framed as a question).

## The data behind the SEO Expert (`src/seo_data.py`)

- **YouTube Analytics** (once per channel: enable the YouTube Analytics API in
  its Google Cloud project, then **Connect Analytics**): per video views, minutes
  watched, average view duration and % watched; the search terms viewers typed on
  YouTube; traffic sources; for one video its retention curve and where viewers
  leave. Impressions and CTR are asked for and used when the API returns them.
- **Keyword demand**: YouTube's own search suggestions for the channel's keywords
  and each video's subject (free; shows what is searched, not how often).
- **Model**: SEO asks Gemini Flash first, then the usual order.
- **Before / after**: every *Apply on YouTube* is recorded; *Check results* compares
  the video's views per day in the 7 days after with the 7 days before
  (Analytics), or with its lifetime average when Analytics is not connected.
