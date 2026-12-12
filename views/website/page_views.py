from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from helpers.reward_helper import get_active_chapter_reward, get_effective_price
from helpers.gem_helper import deduct_gems
from django.contrib.auth.tokens import default_token_generator
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.utils.encoding import force_bytes
from django.urls import reverse
import json
from django.db import transaction
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.conf import settings
from helpers.chapter_access import adjacent_chapters, chapter_has_access, novel_chapters_ordered
from django.db.models import Exists, F, OuterRef, Q, Count, Max
from decorators.login_decorator import login_required
from django.contrib.auth import login, logout, authenticate
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from helpers.gem_pricing import gem_unit_price_mmk, sale_value_mmk
from models.account_deletion_models import AccountDeletionRequestModel
from helpers.mail import send_verification_email, send_reset_email
from core.models import (
    UserModel,
    SliderModel,
    GemModel,
    GenreModel,
    GemOrderModel,
    NovelModel,
    ChapterModel,
    ChapterPurchaseModel,
    ChapterReadModel,
    BookmarkModel,
    AuthorModel,
    AuthorFollowModel,
    CommentModel,
    NovelViewModel,
    NovelPushSubscriptionModel,
    DownloadModel,
)
from views.website.auth_views import change_password_step


# ========================
# Public content helpers
# ========================
def public_novels_qs():
    """Public chapters ရှိသော novel များနှင့် chapter မထည့်ရသေးသော novel များ"""
    public_chapters = ChapterModel.objects.filter(
        novel_id=OuterRef("pk"),
        is_deleted=False,
        is_active=True,
        approval_status=ChapterModel.ApprovalStatus.APPROVED,
    )
    existing_chapters = ChapterModel.objects.filter(
        novel_id=OuterRef("pk"),
        is_deleted=False,
    )

    return (
        NovelModel.objects
        .select_related("author", "author__user")
        .filter(is_deleted=False)
        .filter(
            Exists(public_chapters) | ~Exists(existing_chapters)
        )
        .annotate(
            public_chapter_count=Count(
                "chapters",
                filter=Q(
                    chapters__is_deleted=False,
                    chapters__is_active=True,
                    chapters__approval_status=ChapterModel.ApprovalStatus.APPROVED,
                ),
                distinct=True,
            )
        )
        .distinct()
    )


def chapter_is_public(chapter):
    return (
        not chapter.is_deleted
        and chapter.is_active
        and chapter.approval_status == ChapterModel.ApprovalStatus.APPROVED
    )


# ========================
# Index
# ========================
HOME_NOVEL_LIMIT = 10


def index(request):
    sliders = SliderModel.objects.filter(status=True).order_by("-created_at")

    free_chapters = ChapterModel.objects.filter(
        novel_id=OuterRef("pk"),
        is_deleted=False,
        is_active=True,
        approval_status=ChapterModel.ApprovalStatus.APPROVED,
        is_free=True,
    )
    public_novels = list(
        public_novels_qs()
        .annotate(has_free_chapter=Exists(free_chapters))
        .only(
            "id",
            "title",
            "cover_image",
            "is_completed",
            "views",
            "created_at",
            "novel_type",
            "author_id",
            "author__name",
            "author__user__username",
        )
        .order_by("-created_at")
    )

    newest_novels = sorted(
        public_novels, key=lambda novel: novel.created_at, reverse=True
    )
    used_novel_ids = set()

    def take_unique_novels(candidates):
        selected = []
        for novel in candidates:
            if novel.pk in used_novel_ids:
                continue
            used_novel_ids.add(novel.pk)
            selected.append(novel)
            if len(selected) == HOME_NOVEL_LIMIT:
                break
        return selected

    popular_novels = take_unique_novels(
        sorted(
            public_novels,
            key=lambda novel: (novel.views, novel.created_at),
            reverse=True,
        )
    )
    novels = take_unique_novels(newest_novels)
    translation_novels = take_unique_novels(
        novel for novel in newest_novels if novel.novel_type == "translate"
    )
    fanfic_novels = take_unique_novels(
        novel for novel in newest_novels if novel.novel_type == "fanfic"
    )
    completed_novels = take_unique_novels(
        novel for novel in newest_novels if novel.is_completed
    )
    free_novels = take_unique_novels(
        novel for novel in newest_novels if novel.has_free_chapter
    )

    genres = GenreModel.objects.all()

    context = {
        "sliders": sliders,
        "novels": novels,
        "completed_novels": completed_novels,
        "translation_novels": translation_novels,
        "popular_novels": popular_novels,
        "fanfic_novels": fanfic_novels,
        "free_novels": free_novels,
        "genres": genres,
    }

    return render(request, "website/index.html", context)


def gem(request):
    gems = GemModel.objects.all().order_by("sort_order")
    context = {
        "gems": gems
    }
    return render(request, "website/gem.html", context)


def novel(request):
    novels = public_novels_qs().order_by("-created_at")
    genres = GenreModel.objects.annotate(novel_count=Count('novels'))

    search_query = request.GET.get('search', '')
    genre_filter = request.GET.get('genre', '')
    sort_filter = request.GET.get('sort', '')

    # UUID-based genre id — no int() cast
    active_genre_id = genre_filter if genre_filter else None

    if search_query:
        novels = novels.filter(
            Q(title__icontains=search_query) |
            Q(genres__name__icontains=search_query)
        )

    if active_genre_id:
        novels = novels.filter(genres__id=active_genre_id)

    if sort_filter == 'popular':
        novels = novels.order_by("-views")
    elif sort_filter == 'completed':
        novels = novels.filter(is_completed=True)
    elif sort_filter == 'new':
        novels = novels.order_by("-created_at")
    elif sort_filter == 'fanfic':
        novels = novels.filter(novel_type='fanfic')
    elif sort_filter == 'translation':
        novels = novels.filter(novel_type='translate')
    elif sort_filter == 'own_creation':
        novels = novels.filter(novel_type='own_creation')
    elif sort_filter == 'free':
        novels = novels.filter(
            chapters__is_free=True,
            chapters__is_deleted=False,
            chapters__is_active=True,
            chapters__approval_status=ChapterModel.ApprovalStatus.APPROVED,
        )

    novels = novels.distinct()

    paginator = Paginator(novels, 20)
    page_number = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_number)

    context = {
        "novels": page_obj,
        "page_obj": page_obj,
        "paginator": paginator,
        "genres": genres,
        "search_query": search_query,
        "active_genre_id": active_genre_id,
        "sort_filter": sort_filter,
    }
    return render(request, "website/novel.html", context)


# @login_required("website_login")
def novel_detail(request, id):
    novel = get_object_or_404(NovelModel.objects.select_related("author"), id=id)

    if request.method == "POST":
        if not request.user.is_authenticated:
            return redirect("website_register")

        comment_text = request.POST.get("comment_text", "").strip()
        if comment_text:
            CommentModel.objects.create(
                user=request.user,
                novel=novel,
                content=comment_text,
                created_by=request.user,
                updated_by=request.user,
            )
            messages.success(request, "Your comment has been posted.")
            return redirect("novel_detail", id=id)
        messages.error(request, "Please write a comment before submitting.")

    if request.method == "GET" and request.user.is_authenticated:
        novel_view, created = NovelViewModel.objects.get_or_create(
            user=request.user,
            novel=novel,
        )
        if created:
            NovelModel.objects.filter(id=novel.id).update(views=F("views") + 1)
            novel.refresh_from_db(fields=["views"])

    bookmarked = False
    downloaded = False
    is_following_author = False
    can_follow_author = False
    purchased_chapter_ids = set()
    read_chapter_ids = []

    if request.user.is_authenticated:
        bookmarked = BookmarkModel.objects.filter(user=request.user, novel=novel).exists()
        downloaded = DownloadModel.objects.filter(user=request.user, novel=novel).exists()
        purchased_chapter_ids = set(
            request.user.chapter_purchases.values_list("chapter_id", flat=True)
        )
        read_chapter_ids = list(
            request.user.chapter_reads.values_list("chapter_id", flat=True)
        )
        if novel.author:
            is_following_author = AuthorFollowModel.objects.filter(
                user=request.user, author=novel.author
            ).exists()
            can_follow_author = novel.author.user_id != request.user.id

    active_reward = get_active_chapter_reward(
        request.user if request.user.is_authenticated else None
    )

    # Approved chapter တွေပဲ
    all_chapters = [c for c in novel_chapters_ordered(novel) if chapter_is_public(c)]

    purchasable_chapters = []
    for chapter in all_chapters:
        if len(purchasable_chapters) >= 10:
            break
        if chapter.is_free:
            continue
        if chapter.id in purchased_chapter_ids:
            continue
        purchasable_chapters.append(chapter)

    if active_reward and active_reward.reward_type == "free_read":
        buy_ten_total = 0
    elif active_reward and active_reward.reward_type == "discount_read":
        buy_ten_total = len(purchasable_chapters)
    else:
        buy_ten_total = sum(int(c.gem_price or 0) for c in purchasable_chapters)

    comments = novel.comments.filter(
        is_deleted=False, is_approved=True
    ).select_related("user").order_by("-created_at")

    related_novels = (
        public_novels_qs()
        .filter(genres__in=novel.genres.all())
        .exclude(id=novel.id)
        .order_by("-views")[:6]
    )

    if not related_novels:
        related_novels = (
            public_novels_qs()
            .filter(author=novel.author)
            .exclude(id=novel.id)
            .order_by("-views")[:6]
        )

    context = {
        "novel": novel,
        "bookmarked": bookmarked,
        "downloaded": downloaded,
        "is_following_author": is_following_author,
        "can_follow_author": can_follow_author,
        "chapters_ordered": all_chapters,
        "purchased_chapter_ids": purchased_chapter_ids,
        "read_chapter_ids": read_chapter_ids,
        "buy_ten_count": len(purchasable_chapters),
        "buy_ten_total": buy_ten_total,
        "comments": comments,
        "related_novels": related_novels,
        "active_reward": active_reward,
    }
    return render(request, "website/novel_detail.html", context)


def genre_list(request):
    genres = GenreModel.objects.annotate(novel_count=Count('novels')).order_by('name')
    context = {
        "genres": genres,
    }
    return render(request, "website/genre.html", context)


@login_required("website_login")
def edit_comment(request, id):
    comment = get_object_or_404(CommentModel, id=id, is_deleted=False)
    if comment.user != request.user:
        messages.error(request, "You can only edit your own comment.")
        return redirect("novel_detail", id=comment.novel.id)

    if request.method == "POST":
        comment_text = request.POST.get("comment_text", "").strip()
        if comment_text:
            comment.content = comment_text
            comment.updated_by = request.user
            comment.save()
            messages.success(request, "Comment updated successfully.")
        else:
            messages.error(request, "Please enter a comment before saving.")

    return redirect("novel_detail", id=comment.novel.id)


@login_required("website_login")
def delete_comment(request, id):
    comment = get_object_or_404(CommentModel, id=id, is_deleted=False)
    if comment.user != request.user:
        messages.error(request, "You can only delete your own comment.")
        return redirect("novel_detail", id=comment.novel.id)

    if request.method == "POST":
        comment.soft_delete(user=request.user)
        messages.success(request, "Comment deleted successfully.")

    return redirect("novel_detail", id=comment.novel.id)


def author_profile(request, id):
    author = get_object_or_404(
        AuthorModel.objects.select_related("user"),
        id=id,
    )
    novels = author.novels.filter(
        is_deleted=False,
        chapters__is_deleted=False,
        chapters__is_active=True,
        chapters__approval_status=ChapterModel.ApprovalStatus.APPROVED,
    ).distinct().order_by("-created_at")
    followers = (
        author.follower_records.select_related("user")
        .order_by("-created_at")
    )
    follower_count = followers.count()
    is_following = False
    can_follow = False
    if request.user.is_authenticated:
        is_following = AuthorFollowModel.objects.filter(
            user=request.user, author=author
        ).exists()
        can_follow = author.user_id != request.user.id

    return render(
        request,
        "website/author_profile.html",
        {
            "author": author,
            "novels": novels,
            "followers": followers,
            "follower_count": follower_count,
            "is_following": is_following,
            "can_follow": can_follow,
        },
    )


@login_required("website_login")
def follow_author(request, id):
    author = get_object_or_404(AuthorModel, id=id)

    if author.user_id == request.user.id:
        messages.warning(request, "You cannot follow yourself.")
        return redirect("author_profile", id=author.id)

    if request.method == "POST":
        follow, created = AuthorFollowModel.objects.get_or_create(
            user=request.user,
            author=author,
        )
        if not created:
            follow.delete()
            messages.success(request, f"Unfollowed {author.display_name}.")
        else:
            messages.success(request, f"You are now following {author.display_name}.")

    next_url = request.POST.get("next") or request.GET.get("next")
    if next_url:
        return redirect(next_url)
    return redirect("author_profile", id=author.id)


@login_required("website_login")
def bookmark(request, id):
    novel = get_object_or_404(NovelModel, id=id)

    if not request.user.is_authenticated:
        messages.warning(request, "Please login to save bookmarks.")
        return redirect("website_login")

    if request.method == "POST":
        bookmark, created = BookmarkModel.objects.get_or_create(
            user=request.user,
            novel=novel,
        )
        if not created:
            bookmark.delete()
            messages.success(request, "Removed from bookmarks.")
        else:
            messages.success(request, "Saved to bookmarks.")

    return redirect("novel_detail", id=id)


@login_required("website_login")
def toggle_download(request, id):
    novel = get_object_or_404(NovelModel, id=id)

    if request.method == "POST":

        download, created = DownloadModel.objects.get_or_create(
            user=request.user,
            novel=novel,
        )
        if not created:
            download.delete()
            return JsonResponse({"status": "removed", "message": "Removed from offline downloads."})
        else:
            return JsonResponse({"status": "added", "message": "Downloaded for offline reading."})

    return JsonResponse({"status": "error", "message": "Invalid request method."}, status=400)


@login_required("website_login")
def checkout(request, id):
    gem = get_object_or_404(GemModel, id=id)

    if request.method == "POST":
        payment_screenshot = request.FILES.get("payment_screenshot")
        if not payment_screenshot:
            messages.error(request, "Please upload your payment screenshot.")
        else:
            GemOrderModel.objects.create(
                user=request.user,
                gem=gem,
                gem_amount=gem.gem_amount,
                price=gem.price,
                payment_screenshot=payment_screenshot,
                status=GemOrderModel.STATUS_PENDING,
            )
            messages.success(
                request,
                "Your gem purchase request has been submitted. Admin will approve it before gems are added to your account.",
            )
            return redirect("website_profile")

    context = {
        "gem": gem
    }
    return render(request, "website/checkout.html", context)


def profile(request):
    if not request.user.is_authenticated:
        messages.warning(request, "Please login to view your profile.")
        return redirect("website_login")

    if request.method == "POST":
        username = request.POST.get("username", "").strip()
        email = request.POST.get("email", "").strip()

        if not username or not email:
            messages.error(request, "Username and email are required.")
            return redirect("website_profile")
        if (
            len(username) > UserModel._meta.get_field("username").max_length
            or len(email) > UserModel._meta.get_field("email").max_length
        ):
            messages.error(request, "Username or email is too long.")
            return redirect("website_profile")

        try:
            validate_email(email)
        except ValidationError:
            messages.error(request, "Please enter a valid email address.")
            return redirect("website_profile")

        if UserModel.objects.filter(email=email).exclude(pk=request.user.pk).exists():
            messages.error(request, "Email has already been used!")
            return redirect("website_profile")

        user = request.user
        previous_profile = user.profile
        uploaded_profile = request.FILES.get("profile")
        user.username = username
        user.email = email
        if uploaded_profile:
            user.profile = uploaded_profile

        user.save()
        if uploaded_profile and previous_profile:
            previous_profile.delete(save=False)

        messages.success(request, "Profile updated successfully.")
        return redirect("website_profile")

    bookmarks = request.user.bookmarks.select_related("novel").all()
    gem_orders = request.user.gem_orders.select_related("gem").all().order_by("-created_at")
    chapter_purchases = request.user.chapter_purchases.select_related(
        "chapter", "chapter__novel"
    ).all().order_by("-created_at")

    # Get distinct novels from the user's purchased chapters
    purchased_novels = NovelModel.objects.filter(
        chapters__purchased_by__user=request.user
    ).distinct()

    reading_list = (
        NovelModel.objects.filter(
            chapters__read_by__user=request.user
        )
        .annotate(last_read_at=Max("chapters__read_by__created_at"))
        .order_by("-last_read_at")
        .distinct()
    )

    # Downloaded Novels
    downloaded_novels = DownloadModel.objects.filter(user=request.user).select_related("novel").order_by("-created_at")

    # Author stats: follower count & novel count
    author_profile = None
    follower_count = 0
    novel_count = 0
    following_authors = []
    if hasattr(request.user, "author_profile"):
        author_profile = request.user.author_profile
        follower_count = author_profile.follower_records.count()
        novel_count = author_profile.novels.count()

    # Authors the user is following
    following_authors = (
        AuthorFollowModel.objects.filter(user=request.user)
        .select_related("author", "author__user")
        .order_by("-created_at")
    )

    return render(
        request,
        "website/profile.html",
        {
            "bookmarks": bookmarks,
            "gem_orders": gem_orders,
            "chapter_purchases": chapter_purchases,
            "purchased_novels": purchased_novels,
            "reading_list": reading_list,
            "downloaded_novels": downloaded_novels,
            "author_profile": author_profile,
            "follower_count": follower_count,
            "novel_count": novel_count,
            "following_authors": following_authors,
            "change_password_step": change_password_step(request),
            "active_tab": request.GET.get("tab", "library"),
        },
    )


@login_required("website_login")
def buy_chapter(request, id):
    chapter = get_object_or_404(ChapterModel, id=id)

    # Approve မရသေးတဲ့ chapter ကို ဝယ်လို့မရ
    if not chapter_is_public(chapter):
        messages.warning(request, "This chapter is not available.")
        return redirect("novel_detail", id=chapter.novel.id)

    if ChapterPurchaseModel.objects.filter(user=request.user, chapter=chapter).exists():
        messages.info(request, "You already own this chapter.")
        return redirect("novel_detail", id=chapter.novel.id)

    effective_price, reward_type = get_effective_price(chapter, request.user)

    # free chapter
    if effective_price == 0:
        ChapterPurchaseModel.objects.get_or_create(
            user=request.user,
            chapter=chapter,
            defaults={
                "gems_paid": 0, "free_gems_used": 0, "paid_gems_used": 0,
                "sale_price_mmk": 0, "author_share_mmk": 0,
                "gem_unit_price_mmk": 0, "revenue_share_percent": 0,
            },
        )
        messages.info(request, "🎉 အခမဲ့ ဖတ်ခွင့်ရသည်။")
        return redirect("chapter_detail", id=chapter.id)

    if request.method == "POST":
        payment_method = request.POST.get("payment_method")
        if payment_method == "coupon":
            if request.user.free_gem < effective_price:
                messages.error(request, "Insufficient coupons.")
                return redirect("novel_detail", id=chapter.novel.id)
            free_gems_used = effective_price
            paid_gems_used = 0
        elif payment_method == "gem":
            if request.user.gem < effective_price:
                messages.error(request, "Insufficient gems. Please top up your gems.")
                return redirect("novel_detail", id=chapter.novel.id)
            free_gems_used = 0
            paid_gems_used = effective_price
        else:
            messages.error(request, "Please choose Coupons or Gems.")
            return redirect("novel_detail", id=chapter.novel.id)

        author = chapter.novel.author
        revenue_share_percent = author.revenue_share_percent if author else 0
        unit_price = gem_unit_price_mmk()
        sale_price_mmk = sale_value_mmk(paid_gems_used, free_gems_used)
        author_share_mmk = author.calculate_share(sale_price_mmk) if author else 0

        with transaction.atomic():
            deduct_gems(request.user, free_gems_used, paid_gems_used)
            ChapterPurchaseModel.objects.create(
                user=request.user,
                chapter=chapter,
                gems_paid=effective_price,
                free_gems_used=free_gems_used,
                paid_gems_used=paid_gems_used,
                sale_price_mmk=sale_price_mmk,
                author_share_mmk=author_share_mmk,
                gem_unit_price_mmk=unit_price,
                revenue_share_percent=revenue_share_percent,
            )

        messages.success(request, "Chapter purchased successfully.")

    return redirect("chapter_detail", id=chapter.id)


@login_required("website_login")
def buy_ten_chapters(request, id):
    novel = get_object_or_404(NovelModel.objects.select_related("author"), id=id)
    purchased_chapter_ids = set(
        request.user.chapter_purchases.values_list("chapter_id", flat=True)
    )

    chapters_to_buy = []
    for chapter in novel_chapters_ordered(novel):
        if len(chapters_to_buy) >= 10:
            break
        if not chapter_is_public(chapter):
            continue
        if chapter.is_free or chapter.id in purchased_chapter_ids:
            continue
        chapters_to_buy.append(chapter)

    if not chapters_to_buy:
        messages.info(request, "No chapters available to purchase.")
        return redirect("novel_detail", id=novel.id)

    active_reward = get_active_chapter_reward(request.user)

    if active_reward and active_reward.reward_type == "free_read":
        total_price = 0
    elif active_reward and active_reward.reward_type == "discount_read":
        total_price = len(chapters_to_buy)
    else:
        total_price = sum(int(c.gem_price or 0) for c in chapters_to_buy)

    if request.method == "POST":
        if active_reward and active_reward.reward_type == "free_read":
            payment_method = None
            free_gems_used = 0
            paid_gems_used = 0
        else:
            payment_method = request.POST.get("payment_method")
            if payment_method == "coupon":
                if request.user.free_gem < total_price:
                    messages.error(request, "Insufficient coupons.")
                    return redirect("novel_detail", id=novel.id)
                free_gems_used = total_price
                paid_gems_used = 0
            elif payment_method == "gem":
                if request.user.gem < total_price:
                    messages.error(request, "Insufficient gems. Please top up your gems.")
                    return redirect("novel_detail", id=novel.id)
                free_gems_used = 0
                paid_gems_used = total_price
            else:
                messages.error(request, "Please choose Coupons or Gems.")
                return redirect("novel_detail", id=novel.id)

        author = novel.author
        revenue_share_percent = author.revenue_share_percent if author else 0
        unit_price = gem_unit_price_mmk()

        with transaction.atomic():
            deduct_gems(request.user, free_gems_used, paid_gems_used)

            for chapter in chapters_to_buy:
                effective_price, _ = get_effective_price(chapter, request.user)

                if payment_method == "coupon":
                    ch_free = effective_price
                    ch_paid = 0
                else:
                    ch_free = 0
                    ch_paid = effective_price

                sale_price_mmk = sale_value_mmk(ch_paid, ch_free)
                author_share_mmk = author.calculate_share(sale_price_mmk) if author else 0

                ChapterPurchaseModel.objects.create(
                    user=request.user,
                    chapter=chapter,
                    gems_paid=effective_price,
                    free_gems_used=ch_free,
                    paid_gems_used=ch_paid,
                    sale_price_mmk=sale_price_mmk,
                    author_share_mmk=author_share_mmk,
                    gem_unit_price_mmk=unit_price,
                    revenue_share_percent=revenue_share_percent,
                )

        messages.success(request, f"{len(chapters_to_buy)} chapters purchased successfully.")

    return redirect("novel_detail", id=novel.id)


def chapter_detail(request, id):
    chapter = get_object_or_404(ChapterModel.objects.select_related("novel"), id=id)

    # Approve မရသေးတဲ့ chapter ကို URL တိုက်ရိုက်ရိုက်လည်း မဖတ်ရ (admin ကလွဲ)
    if not chapter_is_public(chapter) and not request.user.is_superuser:
        messages.warning(request, "This chapter is not available.")
        return redirect("novel_detail", id=chapter.novel.id)

    if not chapter_has_access(request.user, chapter):
        messages.warning(request, "Please purchase this chapter to read it.")
        return redirect("novel_detail", id=chapter.novel.id)

    if request.user.is_authenticated:
        ChapterReadModel.objects.get_or_create(user=request.user, chapter=chapter)

    prev_chapter, next_chapter = adjacent_chapters(chapter)

    purchased_chapter_ids = []
    if request.user.is_authenticated:
        purchased_chapter_ids = list(
            request.user.chapter_purchases.values_list("chapter_id", flat=True)
        )

    active_reward = get_active_chapter_reward(
        request.user if request.user.is_authenticated else None
    )

    # prev/next ကို ဖတ်ခွင့်ရှိမရှိ template မှာ tag တိုတိုနဲ့ စစ်နိုင်အောင် ဒီမှာ တွက်ထားပေး
    can_read_prev = bool(prev_chapter and chapter_has_access(request.user, prev_chapter))
    can_read_next = bool(next_chapter and chapter_has_access(request.user, next_chapter))

    return render(
        request,
        "website/chapter_detail.html",
        {
            "chapter": chapter,
            "prev_chapter": prev_chapter,
            "next_chapter": next_chapter,
            "purchased_chapter_ids": purchased_chapter_ids,
            "active_reward": active_reward,
            "can_read_prev": can_read_prev,
            "can_read_next": can_read_next,
        },
    )


def contact_page(request):
    if request.method == "POST":
        name = request.POST.get('name')
        email = request.POST.get('email')
        message = request.POST.get('message')

        if not name or not email or not message:
            messages.error(request, "Please fill all fields")
            return redirect('contact')

        messages.success(request, "We will touch you soon")
        return redirect('contact')

    return render(request, "website/contact.html")


def page404(request):
    return render(request, "website/page404.html")


# ========================
# Account Deletion Views
# ========================
def request_account_deletion(request):
    if request.method == "POST":
        if not request.user.is_authenticated:
            messages.warning(request, "Please log in to submit an account deletion request.")
            return redirect("website_login")

        reason = request.POST.get("reason", "").strip()

        existing_request = AccountDeletionRequestModel.objects.filter(
            user=request.user,
            status=AccountDeletionRequestModel.StatusChoices.PENDING
        ).first()

        if existing_request:
            messages.info(request, "You already have a pending account deletion request.")
            return redirect("website_profile")

        AccountDeletionRequestModel.objects.create(
            user=request.user,
            reason=reason,
            created_by=request.user,
            updated_by=request.user
        )

        messages.success(request, "Your account deletion request has been submitted. Admin will review it.")
        return redirect("website_profile")

    return render(request, "website/account_deletion_request.html")


@login_required("website_login")
def cancel_account_deletion_request(request):
    """Cancel pending account deletion request"""

    deletion_request = AccountDeletionRequestModel.objects.filter(
        user=request.user,
        status=AccountDeletionRequestModel.StatusChoices.PENDING
    ).first()

    if deletion_request:
        deletion_request.delete()
        messages.success(request, "Your account deletion request has been cancelled.")
    else:
        messages.info(request, "No pending deletion request found.")

    return redirect("website_profile")


def privacy_policy(request):
    return render(request, "website/privacy_policy.html")


def privacy_policy_update(request):
    return render(request, "website/privacy_policy_update.html")


@login_required("dashboard_login")
def vapid_public_key(request):
    return JsonResponse({"publicKey": settings.VAPID_PUBLIC_KEY})


@login_required("dashboard_login")
@require_POST
def novel_subscribe(request, novel_id):
    novel = get_object_or_404(NovelModel, id=novel_id)

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, KeyError):
        return JsonResponse({"error": "Invalid data"}, status=400)

    endpoint = data.get("endpoint")
    p256dh_key = data.get("keys", {}).get("p256dh")
    auth_key = data.get("keys", {}).get("auth")

    if not all([endpoint, p256dh_key, auth_key]):
        return JsonResponse({"error": "Missing subscription fields"}, status=400)

    obj, created = NovelPushSubscriptionModel.objects.update_or_create(
        user=request.user,
        novel=novel,
        endpoint=endpoint,
        defaults={
            "p256dh_key": p256dh_key,
            "auth_key": auth_key,
        },
    )

    return JsonResponse({
        "subscribed": True,
        "created": created,
        "message": "Subscribed successfully",
    })


@login_required("dashboard_login")
@require_POST
def novel_unsubscribe(request, novel_id):
    novel = get_object_or_404(NovelModel, id=novel_id)

    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid data"}, status=400)

    endpoint = data.get("endpoint")

    deleted, _ = NovelPushSubscriptionModel.objects.filter(
        user=request.user,
        novel=novel,
        endpoint=endpoint,
    ).delete()

    return JsonResponse({
        "unsubscribed": True,
        "deleted": deleted > 0,
    })


@login_required("dashboard_login")
def subscription_status(request, novel_id):
    novel = get_object_or_404(NovelModel, id=novel_id)
    is_subscribed = NovelPushSubscriptionModel.objects.filter(
        user=request.user,
        novel=novel,
    ).exists()
    return JsonResponse({"subscribed": is_subscribed})
