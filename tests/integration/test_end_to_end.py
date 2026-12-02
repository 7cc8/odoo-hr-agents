"""
End-to-End Integration Tests
Tests complete workflows from Excel upload to final output.
"""

import json

import pytest
import tempfile
import shutil
from pathlib import Path
from unittest.mock import Mock, patch
pd = pytest.importorskip("pandas")
from openpyxl import Workbook
from datetime import datetime, timedelta

# Import agents
from agents.fahas_agent import FahasAgent
from agents.musleh_agent import DECISION_ESCALATE, MuslehAgent, create_musleh_diagnostic_goal
from agents.hares_agent import HaresAgent, OperationType, SecurityDecision
from agents.katib_agent import KatibAgent
from agents.mudaqqiq_agent import MudaqqiqAgent
from agents.muwaffaq_agent import MuwaffaqAgent
from agents.sijil_agent import SijilAgent
from agents.seraj_meta_agent import AgentType, SerajMetaAgent
from agents.base_agent import AgentGoal

# Import support modules
from template_detector import TemplateDetector


class TestEndToEndWorkflows:
    """Test complete end-to-end workflows"""
    
    def setup_method(self):
        """Setup test environment"""
        self.temp_dir = Path(tempfile.mkdtemp())
        self.mock_llm = self._create_mock_llm()
        
        # Initialize agents
        self.musleh = MuslehAgent()
        self.muwaffaq = MuwaffaqAgent()
        self.seraj = SerajMetaAgent()
    
    def teardown_method(self):
        """Cleanup test environment"""
        if self.temp_dir.exists():
            shutil.rmtree(self.temp_dir)
    
    def _create_mock_llm(self):
        """Create mock LLM provider"""
        mock = Mock()
        mock.call.return_value = {"content": "خلاصة اصطناعية"}
        return mock
    
    def _create_test_excel(self, sheet_type: str, num_rows: int = 10) -> Path:
        """Create test Excel file"""
        file_path = self.temp_dir / f"test_{sheet_type}.xlsx"
        wb = Workbook()
        ws = wb.active
        ws.title = sheet_type
        
        if sheet_type == "attendance":
            ws.append(["Employee ID", "Date", "Check In", "Check Out"])
            for i in range(num_rows):
                ws.append([f"EMP{i:03d}", datetime.now().date(), "09:00", "17:00"])
        
        elif sheet_type == "payroll":
            ws.append(["Employee ID", "Basic Salary", "Allowances", "Deductions"])
            for i in range(num_rows):
                ws.append([f"EMP{i:03d}", 5000 + i*100, 500, 200])
        
        elif sheet_type == "leaves":
            ws.append(["Employee ID", "Leave Type", "Start Date", "End Date"])
            for i in range(num_rows):
                ws.append([f"EMP{i:03d}", "Annual", datetime.now().date(), 
                          (datetime.now() + timedelta(days=7)).date()])
        
        elif sheet_type == "new_hire":
            ws.append(["Name", "Email", "Department", "Position", "Start Date"])
            for i in range(num_rows):
                ws.append([f"Employee {i}", f"emp{i}@test.com", "IT", 
                          "Developer", datetime.now().date()])
        
        wb.save(file_path)
        return file_path
    
    @pytest.mark.integration
    def test_query_workflow(self, monkeypatch):
        repository = Mock()
        repository.get_company_ids.return_value = [7]
        repository._models.execute_kw.return_value = 2
        monkeypatch.setattr("odoo_agent_tools._get_repository", lambda *args: repository)
        result = self.seraj.orchestrate({
            "query": "كم عدد الموظفين في الشركة؟",
            "context": {"company_id": 7},
        })
        assert result["success"] is True
        assert result["agents_used"] == [AgentType.FAHAS]
        assert result["agent_results"]["fahas"]["data"]["data"]["count"] == 2
        assert any(call.args[4] == "search_count" for call in repository._models.execute_kw.call_args_list)

    @pytest.mark.integration
    def test_write_workflow(self):
        result = self.seraj.orchestrate({"query": "أنشئ موظف جديد", "context": {}})
        assert result["success"] is False
        katib = result["agent_results"]["katib"]
        assert katib["status"] == "blocked"
        assert katib["error"] == "human approval required"
        assert "katib" not in [handoff.to_agent for handoff in self.seraj.handoffs]

    @pytest.mark.integration
    def test_excel_processing_workflow(self):
        excel_file = self._create_test_excel("attendance", num_rows=50)
        detection = TemplateDetector().detect(str(excel_file))
        assert [sheet.sheet_type for sheet in detection.sheets] == ["attendance"]
        df = pd.read_excel(excel_file)
        assert len(df) == 50
        assert df["Employee ID"].is_unique
        assert set(df["Check In"]) == {"09:00"}
        assert set(df["Check Out"]) == {"17:00"}

    @pytest.mark.integration
    def test_error_healing_workflow(self):
        self.musleh.llm_provider = self.mock_llm
        goal = create_musleh_diagnostic_goal(
            description="Missing employee identity",
            row={"excel_row_number": 2, "fields": {"name": {"value": "Synthetic employee"}}},
            validation_result={"final_status": "rejected", "failure_code": "missing_identity",
                               "reasons": ["Missing verification identifier"]},
            context={"live_snapshot": {"companies": [], "departments": [], "jobs": []}},
        )
        outcome = self.musleh.run(goal)
        assert outcome["status"] == "success"
        assert outcome["result"]["decision"] == DECISION_ESCALATE
        assert not outcome["result"]["patches"]

    @pytest.mark.integration
    def test_matching_workflow(self):
        candidates = [{"id": 1, "name": "John Doe"}, {"id": 2, "name": "Jane Smith"}]
        result = self.muwaffaq.find_match({"query": "John Doe", "candidates": candidates})
        assert result["status"] == "matched"
        assert result["best_match"]["id"] == "1"
        assert result["best_match"]["confidence"] == 1.0

    @pytest.mark.integration
    def test_audit_workflow(self):
        agent = SijilAgent(logs_dir=self.temp_dir)
        agent.llm_provider = self.mock_llm
        ledger = self.temp_dir / agent.audit_log_files[0]
        day = datetime.now().astimezone().isoformat()
        ledger.write_text(json.dumps({
            "timestamp": day, "agent": "katib", "operation_type": "create",
            "success": True, "record_id": 71,
        }) + "\n", encoding="utf-8")
        report = agent.audit({})
        assert report["summary"]["total_operations"] == 1

    @pytest.mark.integration
    def test_full_seraj_orchestration(self):
        result = self.seraj.orchestrate({
            "query": "طابق اسم الموظف Synthetic One",
            "context": {"candidates": ["Synthetic One", "Synthetic Two"]},
        })
        assert result["success"] is True
        assert result["agents_used"] == [AgentType.MUWAFFAQ]
        assert result["agent_results"]["muwaffaq"]["status"] == "success"
        assert [handoff.to_agent for handoff in self.seraj.handoffs] == ["muwaffaq"]
        assert result["reflection"]["success"] is True



class TestStressTesting:
    """Stress tests for high-volume scenarios"""
    
    def setup_method(self):
        """Setup test environment"""
        self.temp_dir = Path(tempfile.mkdtemp())
        self.mock_llm = Mock()
        self.mock_llm.generate.return_value = {"text": "OK", "confidence": 0.9}
    
    def teardown_method(self):
        """Cleanup"""
        if self.temp_dir.exists():
            shutil.rmtree(self.temp_dir)
    
    @pytest.mark.stress
    @pytest.mark.slow
    def test_large_excel_processing(self):
        """Test processing large Excel file (10,000 rows)"""
        # Create large Excel
        file_path = self.temp_dir / "large_test.xlsx"
        wb = Workbook()
        ws = wb.active
        
        ws.append(["Employee ID", "Name", "Department", "Salary"])
        for i in range(10000):
            ws.append([f"EMP{i:05d}", f"Employee {i}", "IT", 5000 + i])
        
        wb.save(file_path)
        
        # Test parsing
        import time
        start = time.time()
        df = pd.read_excel(file_path)
        parse_time = time.time() - start
        
        assert len(df) == 10000
        assert parse_time < 10.0  # Should parse in < 10 seconds
        
        print(f"✅ Parsed 10,000 rows in {parse_time:.2f}s")
    
    @pytest.mark.stress
    def test_concurrent_agent_execution(self):
        """Test multiple agents running concurrently"""
        import concurrent.futures
        
        agents = [
            FahasAgent(),
            MuslehAgent(),
            HaresAgent(),
            KatibAgent(),
        ]
        
        def run_agent(agent):
            with patch.object(agent, 'llm_provider', self.mock_llm):
                goal = AgentGoal(
                    description="Test concurrent execution",
                    context={"test": True}
                )
                return agent.run(goal)
        
        # Run agents concurrently
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(run_agent, agent) for agent in agents]
            results = [f.result() for f in concurrent.futures.as_completed(futures)]
        
        assert len(results) == 4
        print(f"✅ Ran 4 agents concurrently")
    
    @pytest.mark.stress
    def test_memory_usage_under_load(self):
        """Test memory usage during high-load processing"""
        import psutil
        import os
        
        process = psutil.Process(os.getpid())
        initial_memory = process.memory_info().rss / 1024 / 1024  # MB
        
        # Create large dataset
        large_dataset = [
            {"id": i, "data": f"Data {i}" * 100}
            for i in range(1000)
        ]
        
        # Process with agent
        fahas = FahasAgent()
        with patch.object(fahas, 'llm_provider', self.mock_llm):
            for batch in range(10):
                goal = AgentGoal(
                    description="Process batch",
                    context={"batch": large_dataset[batch*100:(batch+1)*100]}
                )
                fahas.run(goal)
        
        final_memory = process.memory_info().rss / 1024 / 1024  # MB
        memory_increase = final_memory - initial_memory
        
        # Memory increase should be reasonable (< 500 MB)
        assert memory_increase < 500
        print(f"✅ Memory increase: {memory_increase:.1f} MB")


class TestSecurityValidation:
    """Security-focused tests"""
    
    def setup_method(self):
        """Setup"""
        self.hares = HaresAgent()
        self.mock_llm = Mock()
        self.mock_llm.generate.return_value = {
            "text": "REJECT",
            "confidence": 0.95
        }
    
    @pytest.mark.security
    def test_sql_injection_prevention(self, monkeypatch):
        # The tool boundary accepts structured domains and rejects raw query arguments.
        from agents.tool_registry import InvalidToolArguments, ToolRegistry, register_odoo_read_tools

        repository = Mock()
        monkeypatch.setattr("odoo_agent_tools._get_repository", repository)
        register_odoo_read_tools()
        with pytest.raises(InvalidToolArguments):
            ToolRegistry.get_instance().execute_tool(
                "search_records", "fahas", {"model": "hr.employee", "query": "unstructured text"},
                read_only=True,
            )
        repository.assert_not_called()

    @pytest.mark.security
    def test_unauthorized_access_prevention(self):
        self.hares.llm_provider = self.mock_llm
        for action in (OperationType.DELETE, OperationType.WRITE, OperationType.UPDATE):
            outcome = self.hares.run(AgentGoal(description="Unauthorized operation"), context={
                "operation": {"type": action, "model": "hr.employee", "fields": ["bank_account_id"]},
                "database": "synthetic-production",
            })
            result = outcome["result"]
            assert result["decision"] == SecurityDecision.DENY
            assert result["violations"]

    @pytest.mark.security
    def test_data_validation(self):
        validator = MudaqqiqAgent()
        assert validator.validate_disciplinary(2, 200, 3).is_valid
        assert not validator.validate_disciplinary(2, 200, 4).is_valid


# Run tests
if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short", "-m", "integration"])
