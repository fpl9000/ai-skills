#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "requests>=2.28.0",
# ]
# ///
"""
GitHub Tag Creator
==================
Create a tag in a GitHub repository through the REST API.

Tags are normally created with `git tag` and published with `git push`.
This script exists for sandboxes (such as some cloud AI agents) whose
network proxy refuses `git push` of tags but permits REST API calls to
api.github.com. It is the one ref operation this skill performs through
the API; branches and other refs should still be managed with `git`.

Two kinds of tag are supported:

- Lightweight (the default): a ref named refs/tags/TAG that points
  directly at a commit. Created with one call, POST /git/refs.

- Annotated (with -m/--message): a tag object that carries a message,
  a tagger and a date, plus a ref pointing at that tag object. Created
  with two calls, POST /git/tags and then POST /git/refs.

The script never moves an existing tag. If TAG already exists it exits
with an error and changes nothing, because moving a published tag
rewrites history that other clones and CI runs may already rely on.

Usage:
    uv run scripts/tag_create.py owner/repo v1.0
    uv run scripts/tag_create.py owner/repo v1.0 --ref main
    uv run scripts/tag_create.py owner/repo v1.0 --ref 9b735af
    uv run scripts/tag_create.py owner/repo v1.0 -m "Release 1.0"

Environment Variables Required:
    GITHUB_TOKEN - Your GitHub Personal Access Token (needs write access
                   to the repository's contents)
"""

import argparse
import json
import sys
from urllib.parse import quote

from github_common import (
    API_BASE, get_token, get_headers, parse_repo,
    make_request_with_retry, handle_api_error, get_default_branch,
)


def resolve_commit_sha(token: str, owner: str, repo: str, ref: str) -> str:
    """
    Resolve a branch name, tag name or (possibly abbreviated) commit SHA
    to a full 40-character commit SHA.

    GET /repos/{owner}/{repo}/commits/{ref} accepts all three forms and
    always returns the commit itself. That matters for annotated tags: their
    ref points at a tag object rather than a commit, and this endpoint
    "peels" the tag object to the commit it names, so the new tag ends up
    on a commit and not on another tag.

    Args:
        token: GitHub Personal Access Token
        owner: Repository owner
        repo: Repository name
        ref: Branch name, tag name, or commit SHA

    Returns:
        The full 40-character commit SHA

    Exits:
        Exits with code 1 if the reference cannot be resolved
    """
    headers = get_headers(token)
    # quote() escapes characters that are unsafe in a URL path. Slashes are
    # left alone because GitHub's ref endpoints take names like "feature/x"
    # as-is.
    url = f"{API_BASE}/repos/{owner}/{repo}/commits/{quote(ref, safe='/')}"
    response = make_request_with_retry('get', url, headers)

    if response.status_code in (404, 422):
        print(f"Error: Reference '{ref}' not found in {owner}/{repo}",
              file=sys.stderr)
        print("It should be a branch name, tag name, or commit SHA",
              file=sys.stderr)
        sys.exit(1)

    handle_api_error(response, f"Reference {ref}")
    return response.json()["sha"]


def tag_exists(token: str, owner: str, repo: str, tag: str) -> bool:
    """
    Check whether refs/tags/TAG already exists.

    GET /git/ref/{ref} (singular "ref") looks for an exact match, unlike
    GET /git/refs/{ref}, which also returns refs that merely start with the
    given name. An exact match is what we want here: an existing tag "m6"
    must block creating "m6", but an existing tag "m60" must not.

    Args:
        token: GitHub Personal Access Token
        owner: Repository owner
        repo: Repository name
        tag: Tag name (without the refs/tags/ prefix)

    Returns:
        True if the tag exists, False if it does not
    """
    headers = get_headers(token)
    url = f"{API_BASE}/repos/{owner}/{repo}/git/ref/tags/{quote(tag, safe='/')}"
    response = make_request_with_retry('get', url, headers)

    if response.status_code == 404:
        return False

    handle_api_error(response, f"Tag {tag}")
    return True


def create_tag_object(
    token: str, owner: str, repo: str, tag: str, message: str, commit_sha: str
) -> str:
    """
    Create an annotated tag object (POST /git/tags).

    This only creates the tag *object* in the repository's object store.
    The tag is not visible as a tag until a ref under refs/tags/ points at
    it, which create_tag_ref() does next. The tagger and date default to
    the token's owner and the current time.

    Args:
        token: GitHub Personal Access Token
        owner: Repository owner
        repo: Repository name
        tag: Tag name stored inside the tag object
        message: Annotation message
        commit_sha: Commit the tag object points at

    Returns:
        SHA of the new tag object
    """
    headers = get_headers(token)
    url = f"{API_BASE}/repos/{owner}/{repo}/git/tags"
    payload = {
        "tag": tag,
        "message": message,
        "object": commit_sha,
        "type": "commit",
    }
    response = make_request_with_retry('post', url, headers, json=payload)
    handle_api_error(response, "Tag object")
    return response.json()["sha"]


def create_tag_ref(
    token: str, owner: str, repo: str, tag: str, target_sha: str
) -> dict:
    """
    Create the ref refs/tags/TAG pointing at target_sha (POST /git/refs).

    For a lightweight tag, target_sha is a commit; for an annotated tag it
    is the tag object made by create_tag_object(). POST /git/refs only
    creates refs and never updates one, so even if another client made the
    same tag after tag_exists() was checked, this call fails with 422
    rather than moving the tag.

    Args:
        token: GitHub Personal Access Token
        owner: Repository owner
        repo: Repository name
        tag: Tag name (without the refs/tags/ prefix)
        target_sha: Commit SHA or tag object SHA

    Returns:
        The ref object GitHub returns
    """
    headers = get_headers(token)
    url = f"{API_BASE}/repos/{owner}/{repo}/git/refs"
    payload = {"ref": f"refs/tags/{tag}", "sha": target_sha}
    response = make_request_with_retry('post', url, headers, json=payload)

    if response.status_code == 422:
        try:
            error_msg = response.json().get("message", "")
        except ValueError:
            error_msg = response.text
        if "already exists" in error_msg.lower():
            print(f"Error: Tag '{tag}' already exists in {owner}/{repo}",
                  file=sys.stderr)
            print("This script never moves an existing tag.", file=sys.stderr)
            sys.exit(1)

    handle_api_error(response, f"Tag {tag}")
    return response.json()


def main():
    parser = argparse.ArgumentParser(
        description="Create a tag in a GitHub repository via the REST API",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Lightweight tag on the head of the default branch
  uv run scripts/tag_create.py owner/repo v1.0

  # Lightweight tag on a branch or a specific commit
  uv run scripts/tag_create.py owner/repo v1.0 --ref release
  uv run scripts/tag_create.py owner/repo v1.0 --ref 9b735af

  # Annotated tag with a message
  uv run scripts/tag_create.py owner/repo v1.0 -m "Release 1.0"

Notes:
  - An existing tag is never moved; the script exits with an error instead.
  - Pushing a tag this way fires "push" events like a git push does, so
    workflows triggered by tags will run.
        """
    )

    parser.add_argument("repo", help="Repository in owner/repo format")
    parser.add_argument("tag", help="Name of the tag to create (e.g. v1.0)")
    parser.add_argument("--ref", "-r",
                        help="Branch, tag, or commit SHA to tag "
                             "(default: head of the default branch)")
    parser.add_argument("--message", "-m",
                        help="Create an annotated tag with this message "
                             "(default: lightweight tag)")
    parser.add_argument("--json", "-j", action="store_true",
                        help="Output as JSON")

    args = parser.parse_args()
    owner, repo = parse_repo(args.repo)

    # Accept "refs/tags/v1.0" as well as "v1.0", since both forms are common.
    tag = args.tag.removeprefix("refs/tags/")
    if not tag:
        print("Error: Tag name is empty", file=sys.stderr)
        sys.exit(1)

    token = get_token()

    # With no --ref, tag whatever the default branch points at right now.
    ref = args.ref or get_default_branch(token, owner, repo)
    commit_sha = resolve_commit_sha(token, owner, repo, ref)

    # Refuse up front if the tag exists, so an annotated run does not leave
    # an orphaned tag object behind. create_tag_ref() refuses too, which
    # covers the case where someone else creates the tag in between.
    if tag_exists(token, owner, repo, tag):
        print(f"Error: Tag '{tag}' already exists in {owner}/{repo}",
              file=sys.stderr)
        print("This script never moves an existing tag.", file=sys.stderr)
        sys.exit(1)

    if args.message:
        target_sha = create_tag_object(
            token, owner, repo, tag, args.message, commit_sha)
        kind = "annotated"
    else:
        target_sha = commit_sha
        kind = "lightweight"

    ref_obj = create_tag_ref(token, owner, repo, tag, target_sha)

    if args.json:
        print(json.dumps({
            "tag": tag,
            "kind": kind,
            "commit_sha": commit_sha,
            "tag_object_sha": target_sha if args.message else None,
            "ref": ref_obj,
        }, indent=2))
    else:
        print(f"✅ Created {kind} tag '{tag}' in {owner}/{repo}")
        print("")
        print(f"Commit: {commit_sha}  (from {ref})")
        if args.message:
            print(f"Tag object: {target_sha}")
        print(f"URL: https://github.com/{owner}/{repo}/releases/tag/{tag}")


if __name__ == "__main__":
    main()
