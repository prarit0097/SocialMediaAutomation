from django.http import Http404
from django.shortcuts import render

from .site_content import all_articles, image_url, related_guides


def blog_index(request):
    return render(request, "accounts/blog_index.html", {"articles": all_articles(request=request).items()})


def blog_article(request, slug):
    articles = all_articles(request=request)
    article = articles.get(slug)
    if article is None:
        raise Http404("Guide not found")
    return render(request, "accounts/blog_article.html", {
        "article": article,
        "article_image": image_url(article.image),
        "related_guides": related_guides(slug, articles),
    })
