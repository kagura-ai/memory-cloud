"""Tests for Japanese tokenizer (Issue #1)."""

from utils.tokenizer import tokenize_for_search


class TestTokenizeForSearch:
    """Test tokenize_for_search utility."""

    def test_empty_string(self):
        assert tokenize_for_search("") == ""

    def test_none_like(self):
        assert tokenize_for_search("") == ""

    def test_english_passthrough(self):
        result = tokenize_for_search("Fixed authentication error in JWT")
        assert result == "fixed authentication error in jwt"

    def test_japanese_lemmatization(self):
        result = tokenize_for_search("Pythonの認証エラーを修正した")
        tokens = result.split()
        assert "python" in tokens
        assert "認証" in tokens
        assert "エラー" in tokens
        assert "修正" in tokens
        # 修正した → 修正 + する, lemmatized to the normalized form 為る (#2986)
        assert "為る" in tokens

    def test_japanese_verb_conjugation(self):
        result = tokenize_for_search("走ったことがある")
        tokens = result.split()
        assert "走る" in tokens  # 走った → 走る
        assert "こと" in tokens
        assert "有る" in tokens  # ある, as its normalized form (#2986)

    def test_stop_words_removed(self):
        result = tokenize_for_search("データベースのテーブルを変更した")
        tokens = result.split()
        # Particles should be excluded
        assert "の" not in tokens
        assert "を" not in tokens
        assert "た" not in tokens
        # Content words should remain
        assert "データベース" in tokens
        assert "テーブル" in tokens
        assert "変更" in tokens

    def test_mixed_japanese_english(self):
        result = tokenize_for_search("JWTの認証エラーをfixした")
        tokens = result.split()
        assert "jwt" in tokens
        assert "認証" in tokens
        assert "エラー" in tokens
        assert "fix" in tokens

    def test_katakana(self):
        result = tokenize_for_search("サーバーを構築した")
        tokens = result.split()
        assert "サーバー" in tokens
        assert "構築" in tokens


def test_cjk_char_count_counts_kana_and_ideographs_only():
    from utils.tokenizer import cjk_char_count

    assert cjk_char_count("abc 123") == 0
    assert cjk_char_count("認証エラーはJWT") == 6
    # Full-width digits and Japanese punctuation are not counted.
    assert cjk_char_count("１２３、。！") == 0
