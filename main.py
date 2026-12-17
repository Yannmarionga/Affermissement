@app.get("/api/debug/auth-test")
def debug_auth_test(
    username: str = "SHIT_BLC003",
    password: str = "BLK-8608",
    db: Session = Depends(database.get_db),
):
    u_clean = username.strip().upper()
    p_clean = password.strip()
    user = db.query(models.UserDB).filter(models.UserDB.username == u_clean).first()
    bloc = (
        db.query(models.BlocDB)
        .filter(models.BlocDB.identifiant_bloc == u_clean)
        .first()
        if hasattr(models, "BlocDB")
        else None
    )
    all_users = [u.username for u in db.query(models.UserDB).all()]
    return {
        "username_tested": u_clean,
        "password_tested": p_clean,
        "user_found": bool(user),
        "user_role": user.role if user else None,
        "password_hash_prefix": user.password_hash[:25] if user else None,
        "verify_result": _verify_password(p_clean, user.password_hash) if user else False,
        "bloc_code_acces": bloc.code_acces if bloc else None,
        "all_users_in_db": all_users,
    }
