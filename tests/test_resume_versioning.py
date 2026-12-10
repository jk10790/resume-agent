"""
Unit tests for resume versioning service.
"""

import pytest
import tempfile
import shutil
from datetime import datetime
from resume_agent.models.resume import Resume, JobDescription
from resume_agent.services.resume_versioning import ResumeVersionService, ResumeVersion


class TestResumeVersion:
    """Tests for ResumeVersion"""
    
    def test_version_creation(self):
        """Test creating a version"""
        resume = Resume(content="Test content")
        version = ResumeVersion(resume=resume)
        
        assert version.resume.content == "Test content"
        assert version.version_id.startswith("v")
        assert isinstance(version.created_at, datetime)
    
    def test_version_to_dict(self):
        """Test converting version to dictionary"""
        resume = Resume(content="Test", doc_id="doc123")
        job = JobDescription(title="Engineer", company="Corp", content="JD")
        version = ResumeVersion(resume=resume, job=job, notes="Test notes")
        
        data = version.to_dict()
        assert data["resume_content"] == "Test"
        assert data["resume_doc_id"] == "doc123"
        assert data["job_title"] == "Engineer"
        assert data["notes"] == "Test notes"
    
    def test_version_from_dict(self):
        """Test creating version from dictionary"""
        data = {
            "version_id": "v123",
            "resume_content": "Test",
            "resume_version": "1.0",
            "resume_source": "google_docs",
            "resume_doc_id": "doc123",
            "job_title": "Engineer",
            "job_company": "Corp",
            "job_url": "http://example.com",
            "created_at": datetime.now().isoformat(),
            "parent_version_id": None,
            "notes": "Test"
        }
        
        version = ResumeVersion.from_dict(data)
        assert version.version_id == "v123"
        assert version.resume.content == "Test"
        assert version.job.title == "Engineer"


class TestResumeVersionService:
    """Tests for ResumeVersionService"""
    
    @pytest.fixture
    def temp_dir(self):
        """Create temporary directory for tests"""
        temp_path = tempfile.mkdtemp()
        yield temp_path
        shutil.rmtree(temp_path)
    
    @pytest.fixture
    def version_service(self, temp_dir):
        """Create version service with temp directory"""
        return ResumeVersionService(storage_path=temp_dir)
    
    def test_save_version(self, version_service):
        """Test saving a version"""
        resume = Resume(content="Test content")
        version = version_service.save_version(resume)
        
        assert version.version_id is not None
        assert version.resume.content == "Test content"

    def test_saved_version_is_persisted(self, version_service, temp_dir):
        """A saved version survives a reload from disk."""
        job = JobDescription(title="Engineer", company="Corp", content="JD")
        saved = version_service.save_version(Resume(content="Persisted"), job=job, notes="n")

        reloaded = ResumeVersionService(storage_path=temp_dir).versions[saved.version_id]
        assert reloaded.resume.content == "Persisted"
        assert reloaded.job.title == "Engineer"
        assert reloaded.notes == "n"
