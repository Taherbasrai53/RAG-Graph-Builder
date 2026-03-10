// sample/SampleConsolidationService.cs
// A representative sample for testing the parser locally.
// Mirrors patterns common in the SubConsolidation module.

using System;
using HostAnalytics.EPM.Consolidation.Contracts;
using HostAnalytics.EPM.Consolidation.Entities;

namespace HostAnalytics.EPM.Consolidation.Services
{
    public class SampleConsolidationService : IConsolidationService
    {
        private readonly IGroupStatusRepository _statusRepo;
        private readonly IEliminationService _elimService;
        private readonly IAuditLogger _auditLogger;

        public SampleConsolidationService(
            IGroupStatusRepository statusRepo,
            IEliminationService elimService,
            IAuditLogger auditLogger)
        {
            _statusRepo = statusRepo;
            _elimService = elimService;
            _auditLogger = auditLogger;
        }

        public RunResult Execute(int groupId, int periodId)
        {
            var lockAcquired = AcquireLock(groupId, periodId);
            if (!lockAcquired)
                return RunResult.LockTimeout;

            try
            {
                var elimResult = _elimService.RunElimination(groupId, periodId);
                FinalizeStatus(groupId, periodId, elimResult);
                _auditLogger.LogCompletion(groupId, periodId, elimResult);
                return RunResult.Success;
            }
            catch (Exception ex)
            {
                _auditLogger.LogFailure(groupId, periodId, ex);
                return RunResult.Failed;
            }
        }

        private void FinalizeStatus(int groupId, int periodId, ElimResult result)
        {
            if (result.Success)
            {
                _statusRepo.SetStatus(groupId, periodId, ConsolidationStatus.Consolidated);
            }
            // Note: no else branch — status not updated on failure
        }

        private bool AcquireLock(int groupId, int periodId)
        {
            return _statusRepo.TryAcquireLock(groupId, periodId);
        }
    }
}