"""TWmeme social posting pipeline.

Read-only selection from the existing Neon `public.memes` table, a local
review/approval queue, retry handling, and official Meta Graph API clients
for Threads, Instagram, and Facebook Pages.
"""

__version__ = "0.1.0"
