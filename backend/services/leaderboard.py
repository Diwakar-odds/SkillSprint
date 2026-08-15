import json
from sqlalchemy.orm import Session
from sqlalchemy import func
import redis

from models import User, QuizSubmission, ContestSubmission, ContestParticipation

def calculate_and_cache_user_stats(user_id: int, db: Session, redis_client: redis.Redis):
    # Fetch user details
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        return

    # Quiz stats
    quiz_stats = (
        db.query(
            func.count(QuizSubmission.id).label("attempts"),
            func.coalesce(func.sum(QuizSubmission.score), 0).label("score"),
        )
        .filter(QuizSubmission.user_id == user_id)
        .first()
    )
    quiz_attempts = quiz_stats.attempts or 0
    quiz_score = quiz_stats.score or 0

    # Contest stats
    contest_stats = (
        db.query(func.count(ContestSubmission.id).label("submissions"))
        .filter(ContestSubmission.user_id == user_id)
        .first()
    )
    contest_submissions = contest_stats.submissions or 0

    # Participation stats
    participation_stats = (
        db.query(func.count(ContestParticipation.id).label("joined"))
        .filter(ContestParticipation.user_id == user_id)
        .first()
    )
    contests_joined = participation_stats.joined or 0

    # Calculate points
    total_points = (
        (quiz_score * 10)
        + (quiz_attempts * 5)
        + (contests_joined * 15)
        + (contest_submissions * 20)
        + (user.extra_xp or 0)
    )

    # Only users with points > 0 should be on leaderboard
    if total_points <= 0:
        redis_client.zrem("leaderboard", user_id)
        redis_client.delete(f"user_stats:{user_id}")
        return

    # Update sorted set
    redis_client.zadd("leaderboard", {str(user_id): total_points})

    # Prepare entry
    entry = {
        "id": user.id,
        "name": user.name,
        "avatar_url": user.avatar_url,
        "branch": user.branch,
        "year": user.year,
        "quiz_attempts": quiz_attempts,
        "quiz_score": quiz_score,
        "contests_joined": contests_joined,
        "contest_submissions": contest_submissions,
        "total_points": total_points,
    }

    # Update hash
    redis_client.set(f"user_stats:{user_id}", json.dumps(entry))

def backfill_leaderboard(db: Session, redis_client: redis.Redis):
    """Fallback method to calculate aggregates for all users and populate Redis."""
    
    quiz_stats = (
        db.query(
            QuizSubmission.user_id.label("user_id"),
            func.count(QuizSubmission.id).label("quiz_attempts"),
            func.coalesce(func.sum(QuizSubmission.score), 0).label("quiz_score"),
        )
        .group_by(QuizSubmission.user_id)
        .subquery()
    )

    contest_stats = (
        db.query(
            ContestSubmission.user_id.label("user_id"),
            func.count(ContestSubmission.id).label("contest_submissions"),
        )
        .group_by(ContestSubmission.user_id)
        .subquery()
    )

    participation_stats = (
        db.query(
            ContestParticipation.user_id.label("user_id"),
            func.count(ContestParticipation.id).label("contests_joined"),
        )
        .group_by(ContestParticipation.user_id)
        .subquery()
    )

    total_points = (
        func.coalesce(quiz_stats.c.quiz_score, 0) * 10
        + func.coalesce(quiz_stats.c.quiz_attempts, 0) * 5
        + func.coalesce(participation_stats.c.contests_joined, 0) * 15
        + func.coalesce(contest_stats.c.contest_submissions, 0) * 20
        + func.coalesce(User.extra_xp, 0)
    )

    rows = (
        db.query(
            User,
            func.coalesce(quiz_stats.c.quiz_attempts, 0).label("quiz_attempts"),
            func.coalesce(quiz_stats.c.quiz_score, 0).label("quiz_score"),
            func.coalesce(participation_stats.c.contests_joined, 0).label("contests_joined"),
            func.coalesce(contest_stats.c.contest_submissions, 0).label("contest_submissions"),
            total_points.label("total_points"),
        )
        .outerjoin(quiz_stats, quiz_stats.c.user_id == User.id)
        .outerjoin(contest_stats, contest_stats.c.user_id == User.id)
        .outerjoin(participation_stats, participation_stats.c.user_id == User.id)
        .filter(total_points > 0)
        .all()
    )

    pipeline = redis_client.pipeline()
    for row in rows:
        user = row.User
        points = int(row.total_points or 0)
        entry = {
            "id": user.id,
            "name": user.name,
            "avatar_url": user.avatar_url,
            "branch": user.branch,
            "year": user.year,
            "quiz_attempts": row.quiz_attempts,
            "quiz_score": row.quiz_score,
            "contests_joined": row.contests_joined,
            "contest_submissions": row.contest_submissions,
            "total_points": points,
        }
        pipeline.zadd("leaderboard", {str(user.id): points})
        pipeline.set(f"user_stats:{user.id}", json.dumps(entry))
    
    pipeline.execute()
