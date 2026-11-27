import socket
from uuid import UUID

from fastapi import APIRouter, HTTPException

from backend.crawler.models import CrawlCreate, CrawlResponse, PageResponse
from backend.crawler.store import create_crawl, get_crawl, get_pages
from backend.crawler.urls import UnsafeURL, validate_destination

router = APIRouter(prefix="/crawls", tags=["crawls"])


@router.post("", response_model=CrawlResponse, status_code=201)
def submit_crawl(request: CrawlCreate):
    try:
        validate_destination(request.url)
    except UnsafeURL as error:
        raise HTTPException(422, str(error)) from error
    except socket.gaierror as error:
        raise HTTPException(503, "Seed hostname could not be resolved; retry later") from error
    return get_crawl(create_crawl(request))


@router.get("/{crawl_id}", response_model=CrawlResponse)
def read_crawl(crawl_id: UUID):
    crawl = get_crawl(crawl_id)
    if crawl is None:
        raise HTTPException(404, "Crawl not found")
    return crawl


@router.get("/{crawl_id}/pages", response_model=list[PageResponse])
def read_pages(crawl_id: UUID):
    if get_crawl(crawl_id) is None:
        raise HTTPException(404, "Crawl not found")
    return get_pages(crawl_id)
