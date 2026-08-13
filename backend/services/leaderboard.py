import json
from typing import List, Optional
from sqlalchemy.orm import Session
from sqlalchemy import func

from redis_client import redis_client
from models import User, QuizSubmission, ContestSubmission, ContestParticipation
from schemas import LeaderboardEntryOut

LEADERBOARD_RANK_KEY = "leaderboard:rank"
LEADERBOARD_USER_PREFIX = "leaderboard:user:"

def _badge_for_points(points: int) -> str:
    if points >= 1500:
        return "Elite"
    if points >= 1000:
        return "Pro"
    if points >= 500:
        return "Advanced"
    if points >= 200:
        return "Intermediate"
    return "Starter"

class LeaderboardService:
    @staticmethod
    def update_user_xp(user_id: int, db: Session):
        """
        Re-calculates a user's total points and updates the Redis leaderboard synchronously.
        Intended to be dispatched to a BackgroundTask to prevent blocking the HTTP response.
        """
        try:
            # Query Quiz Attempts and Score
            quiz_stats = db.query(
                func.count(QuizSubmission.id).label("attempts"),
                func.coalesce(func.sum(QuizSubmission.score), 0).label("score")
            ).filter(QuizSubmission.user_id == user_id).first()

            # Query Contest Submissions
            contest_stats = db.query(
                func.count(ContestSubmission.id).label("submissions")
            ).filter(ContestSubmission.user_id == user_id).first()

            # Query Contest Participations
            participation_stats = db.query(
                func.count(ContestParticipation.id).label("joined")
            ).filter(ContestParticipation.user_id == user_id).first()

            # Get User Details
            user = db.query(User).filter(User.id == user_id).first()
            if not user:
                return

            quiz_attempts = int(quiz_stats.attempts or 0)
            quiz_score = int(quiz_stats.score or 0)
            contests_joined = int(participation_stats.joined or 0)
            contest_submissions = int(contest_stats.submissions or 0)
            extra_xp = int(user.extra_xp or 0)

            total_points = (
                quiz_score * 10
                + quiz_attempts * 5
                + contests_joined * 15
                + contest_submissions * 20
                + extra_xp
            )

            # Update cache only if points > 0
            if total_points > 0:
                entry = LeaderboardEntryOut(
                    id=user.id,
                    name=user.name,
                    avatar_url=user.avatar_url,
                    branch=user.branch,
                    year=user.year,
                    domain=user.domain,
                    subject=user.subject,
                    quiz_attempts=quiz_attempts,
                    quiz_score=quiz_score,
                    contests_joined=contests_joined,
                    contest_submissions=contest_submissions,
                    total_points=total_points,
                    badge=_badge_for_points(total_points),
                    rank=0, # Rank is populated at retrieval time based on ZREVRANGE
                )
                
                # ZADD payload
                redis_client.zadd(LEADERBOARD_RANK_KEY, {str(user.id): total_points})
                # HSET User Payload
                redis_client.set(f"{LEADERBOARD_USER_PREFIX}{user.id}", entry.model_dump_json())

        except Exception as e:
            print(f"Failed to update Redis cache for user {user_id}: {e}")

    @staticmethod
    def get_top_users(limit: int) -> Optional[List[LeaderboardEntryOut]]:
        """
        Retrieves the top users directly from Redis completely bypassing the DB.
        Returns None if Redis cache is empty or down, prompting a fallback.
        """
        try:
            # Check if redis has data
            if not redis_client.exists(LEADERBOARD_RANK_KEY):
                return None
            
            top_user_ids = redis_client.zrevrange(LEADERBOARD_RANK_KEY, 0, limit - 1)
            if not top_user_ids:
                return None

            pipeline = redis_client.pipeline()
            for uid in top_user_ids:
                pipeline.get(f"{LEADERBOARD_USER_PREFIX}{uid}")
            
            raw_entries = pipeline.execute()

            leaderboard = []
            for rank, raw_json in enumerate(raw_entries, start=1):
                if raw_json:
                    entry_dict = json.loads(raw_json)
                    entry_dict['rank'] = rank
                    leaderboard.append(LeaderboardEntryOut(**entry_dict))

            # Since the db may have tied scores, we just rely on Redis's lexicographical fallback for ties
            return leaderboard
        except Exception as e:
            print(f"Failed to fetch leaderboard from Redis: {e}")
            return None
