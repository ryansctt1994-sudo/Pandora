use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyDict;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

/// Domain separation tag for block hashes; the trailing byte is the version.
const HASH_DOMAIN_V2: &[u8] = b"pandora/aethel-block\x00\x02";

/// Represents a block from Æthel Forge
#[derive(Debug, Clone, Serialize, Deserialize)]
#[pyclass(from_py_object)]
pub struct AethelBlock {
    #[pyo3(get, set)]
    pub index: u64,
    #[pyo3(get, set)]
    pub timestamp: f64,
    #[pyo3(get, set)]
    pub data: String,
    #[pyo3(get, set)]
    pub previous_hash: String,
    #[pyo3(get, set)]
    pub hash: String,
    #[pyo3(get, set)]
    pub ergotropy: f64,
}

#[pymethods]
impl AethelBlock {
    #[new]
    pub fn new(
        index: u64,
        timestamp: f64,
        data: String,
        previous_hash: String,
        ergotropy: f64,
    ) -> Self {
        let mut block = AethelBlock {
            index,
            timestamp,
            data,
            previous_hash,
            hash: String::new(),
            ergotropy,
        };
        block.hash = block.calculate_hash();
        block
    }

    /// Calculate the hash of the block
    ///
    /// Version 2 encoding: a domain tag, then each field in a fixed order with
    /// fixed-width numbers and length-prefixed strings, so two different blocks
    /// can never share a preimage. Version 1 concatenated the fields' display
    /// strings with no delimiter, so (timestamp 1.5, data "5x") and
    /// (timestamp 1.55, data "x") hashed identically and an altered block
    /// still verified.
    pub fn calculate_hash(&self) -> String {
        let mut hasher = Sha256::new();
        hasher.update(HASH_DOMAIN_V2);
        hasher.update(self.index.to_be_bytes());
        hasher.update(self.timestamp.to_bits().to_be_bytes());
        hasher.update(self.ergotropy.to_bits().to_be_bytes());
        for field in [&self.data, &self.previous_hash] {
            hasher.update((field.len() as u64).to_be_bytes());
            hasher.update(field.as_bytes());
        }
        format!("{:x}", hasher.finalize())
    }

    /// Verify the block's hash
    pub fn verify_hash(&self) -> bool {
        self.hash == self.calculate_hash()
    }
}

/// Configuration for Ouroboros sync
#[derive(Debug, Clone)]
#[pyclass(from_py_object)]
pub struct OuroborosSyncConfig {
    #[pyo3(get, set)]
    pub ergotropy_threshold: f64,
    #[pyo3(get, set)]
    pub stability_window: usize,
    #[pyo3(get, set)]
    pub max_recursion_depth: usize,
}

#[pymethods]
impl OuroborosSyncConfig {
    #[new]
    pub fn new(
        ergotropy_threshold: f64,
        stability_window: usize,
        max_recursion_depth: usize,
    ) -> PyResult<Self> {
        let config = OuroborosSyncConfig {
            ergotropy_threshold,
            stability_window,
            max_recursion_depth,
        };
        config.validate().map_err(PyValueError::new_err)?;
        Ok(config)
    }
}

impl OuroborosSyncConfig {
    /// Reject configurations that silently disable a consensus check.
    ///
    /// A NaN or infinite threshold makes the ergotropy comparison meaningless,
    /// a zero stability window makes the stability average 0/0 = NaN (so every
    /// deviation test passes), and a zero recursion depth returns "stable"
    /// before any comparison runs. Each of these fails open, so each is refused.
    pub fn validate(&self) -> Result<(), String> {
        if !self.ergotropy_threshold.is_finite() {
            return Err(format!(
                "ergotropy_threshold must be finite, got {}",
                self.ergotropy_threshold
            ));
        }
        if self.stability_window == 0 {
            return Err("stability_window must be at least 1".to_string());
        }
        if self.max_recursion_depth == 0 {
            return Err("max_recursion_depth must be at least 1".to_string());
        }
        Ok(())
    }
}

impl Default for OuroborosSyncConfig {
    fn default() -> Self {
        OuroborosSyncConfig {
            ergotropy_threshold: 0.5,
            stability_window: 10,
            max_recursion_depth: 5,
        }
    }
}

/// Validation result for a block
#[derive(Debug, Clone, Serialize, Deserialize)]
#[pyclass]
pub struct ValidationResult {
    #[pyo3(get)]
    pub valid: bool,
    #[pyo3(get)]
    pub reason: String,
    #[pyo3(get)]
    pub ergotropy_check: bool,
    #[pyo3(get)]
    pub stability_check: bool,
    #[pyo3(get)]
    pub hash_check: bool,
    #[pyo3(get)]
    pub chain_check: bool,
}

#[pymethods]
impl ValidationResult {
    fn __repr__(&self) -> String {
        format!(
            "ValidationResult(valid={}, reason='{}', ergotropy_check={}, stability_check={}, hash_check={}, chain_check={})",
            self.valid, self.reason, self.ergotropy_check, self.stability_check, self.hash_check, self.chain_check
        )
    }
}

/// Main Ouroboros sync consensus mechanism
#[pyclass]
pub struct OuroborosSync {
    config: OuroborosSyncConfig,
    blockchain: Vec<AethelBlock>,
    stability_history: Vec<f64>,
}

#[pymethods]
impl OuroborosSync {
    #[new]
    pub fn new(config: Option<OuroborosSyncConfig>) -> PyResult<Self> {
        let config = config.unwrap_or_default();
        // Re-validate here: the config's Python setters can change its fields
        // after OuroborosSyncConfig::new has checked them.
        config.validate().map_err(PyValueError::new_err)?;
        Ok(OuroborosSync {
            config,
            blockchain: Vec::new(),
            stability_history: Vec::new(),
        })
    }

    /// Validate a block from Æthel Forge
    pub fn validate_block(&mut self, block: &AethelBlock) -> ValidationResult {
        // Check 1: Verify block hash
        let hash_check = block.verify_hash();
        if !hash_check {
            return ValidationResult {
                valid: false,
                reason: "Block hash verification failed".to_string(),
                ergotropy_check: false,
                stability_check: false,
                hash_check,
                chain_check: false,
            };
        }

        // Check 1b: ergotropy must be finite. An infinite value passes the
        // threshold and then makes every later stability deviation inf <= inf,
        // so one such block would disable the stability check for the chain.
        if !block.ergotropy.is_finite() || !block.timestamp.is_finite() {
            return ValidationResult {
                valid: false,
                reason: format!(
                    "Ergotropy and timestamp must be finite, got {} and {}",
                    block.ergotropy, block.timestamp
                ),
                ergotropy_check: false,
                stability_check: false,
                hash_check,
                chain_check: false,
            };
        }

        // Check 2: Verify chain continuity
        let chain_check = if let Some(last_block) = self.blockchain.last() {
            // Check index continuity
            if Some(block.index) != last_block.index.checked_add(1) {
                return ValidationResult {
                    valid: false,
                    reason: format!(
                        "Block index {} does not follow previous index {}",
                        block.index, last_block.index
                    ),
                    ergotropy_check: false,
                    stability_check: false,
                    hash_check,
                    chain_check: false,
                };
            }

            // Check hash continuity
            if block.previous_hash != last_block.hash {
                return ValidationResult {
                    valid: false,
                    reason: "Block previous_hash does not match last block hash".to_string(),
                    ergotropy_check: false,
                    stability_check: false,
                    hash_check,
                    chain_check: false,
                };
            }

            true
        } else {
            // Genesis block must have index 0
            if block.index != 0 {
                return ValidationResult {
                    valid: false,
                    reason: format!("Genesis block must have index 0, got {}", block.index),
                    ergotropy_check: false,
                    stability_check: false,
                    hash_check,
                    chain_check: false,
                };
            }
            true
        };

        // Check 3: Ergotropy threshold check
        let ergotropy_check = self.check_ergotropy_threshold(block.ergotropy);
        if !ergotropy_check {
            return ValidationResult {
                valid: false,
                reason: format!(
                    "Ergotropy {} below threshold {}",
                    block.ergotropy, self.config.ergotropy_threshold
                ),
                ergotropy_check,
                stability_check: false,
                hash_check,
                chain_check,
            };
        }

        // Check 4: Recursive stability check
        let stability_check = self.check_recursive_stability(block.ergotropy);
        if !stability_check {
            return ValidationResult {
                valid: false,
                reason: "Recursive stability check failed".to_string(),
                ergotropy_check,
                stability_check,
                hash_check,
                chain_check,
            };
        }

        // All checks passed
        ValidationResult {
            valid: true,
            reason: "Block validated successfully".to_string(),
            ergotropy_check,
            stability_check,
            hash_check,
            chain_check,
        }
    }

    /// Add a validated block to the blockchain
    pub fn add_block(&mut self, block: AethelBlock) -> PyResult<bool> {
        Ok(self.push_validated(block))
    }

    /// Get the current blockchain length
    pub fn get_chain_length(&self) -> usize {
        self.blockchain.len()
    }

    /// Get the last block in the chain
    pub fn get_last_block(&self) -> Option<AethelBlock> {
        self.blockchain.last().cloned()
    }

    /// Get block by index
    pub fn get_block(&self, index: usize) -> Option<AethelBlock> {
        self.blockchain.get(index).cloned()
    }

    /// Get stability statistics
    pub fn get_stability_stats(&self, py: Python<'_>) -> PyResult<Py<PyDict>> {
        {
            let dict = PyDict::new(py);

            if self.stability_history.is_empty() {
                dict.set_item("mean", 0.0)?;
                dict.set_item("variance", 0.0)?;
                dict.set_item("min", 0.0)?;
                dict.set_item("max", 0.0)?;
                dict.set_item("count", 0)?;
            } else {
                let mean = self.stability_history.iter().sum::<f64>()
                    / self.stability_history.len() as f64;
                let variance = self
                    .stability_history
                    .iter()
                    .map(|x| (x - mean).powi(2))
                    .sum::<f64>()
                    / self.stability_history.len() as f64;
                let min = self
                    .stability_history
                    .iter()
                    .cloned()
                    .fold(f64::INFINITY, f64::min);
                let max = self
                    .stability_history
                    .iter()
                    .cloned()
                    .fold(f64::NEG_INFINITY, f64::max);

                dict.set_item("mean", mean)?;
                dict.set_item("variance", variance)?;
                dict.set_item("min", min)?;
                dict.set_item("max", max)?;
                dict.set_item("count", self.stability_history.len())?;
            }

            Ok(dict.unbind())
        }
    }

    /// Reset the blockchain
    pub fn reset(&mut self) {
        self.blockchain.clear();
        self.stability_history.clear();
    }
}

impl OuroborosSync {
    /// Append the block if it validates; return whether it was appended.
    /// Pure Rust, so it can be unit tested without a Python interpreter.
    fn push_validated(&mut self, block: AethelBlock) -> bool {
        if !self.validate_block(&block).valid {
            return false;
        }
        self.stability_history.push(block.ergotropy);
        // Keep only the last stability_window entries
        if self.stability_history.len() > self.config.stability_window {
            self.stability_history.remove(0);
        }
        self.blockchain.push(block);
        true
    }

    /// Check if ergotropy meets the threshold
    fn check_ergotropy_threshold(&self, ergotropy: f64) -> bool {
        ergotropy >= self.config.ergotropy_threshold
    }

    /// Check recursive stability using historical data
    fn check_recursive_stability(&self, current_ergotropy: f64) -> bool {
        if self.stability_history.is_empty() {
            // First block is always considered stable
            return true;
        }

        // Calculate stability recursively with exponential weighting
        self.recursive_stability_check(
            &self.stability_history,
            current_ergotropy,
            0,
            self.config.max_recursion_depth,
        )
    }

    /// Recursive stability check with depth limit
    fn recursive_stability_check(
        &self,
        history: &[f64],
        current: f64,
        depth: usize,
        max_depth: usize,
    ) -> bool {
        if depth >= max_depth || history.is_empty() {
            return true;
        }

        // Calculate simple average of recent history
        let window_size = std::cmp::min(history.len(), self.config.stability_window);
        let recent_history = &history[history.len().saturating_sub(window_size)..];

        let avg = recent_history.iter().sum::<f64>() / recent_history.len() as f64;

        // Check if current value is within acceptable deviation
        let deviation = (current - avg).abs();
        // More lenient threshold: 50% deviation or 0.5 absolute, whichever is larger
        let threshold = (0.5 * avg.abs()).max(0.5);

        if deviation > threshold {
            return false;
        }

        // Recursively check with reduced window (less strict at deeper levels)
        if history.len() > 1 && depth < max_depth - 1 {
            let reduced_history = &history[..history.len() - 1];
            self.recursive_stability_check(reduced_history, avg, depth + 1, max_depth)
        } else {
            true
        }
    }
}

/// Python module definition
#[pymodule]
fn ouroboros_sync(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<AethelBlock>()?;
    m.add_class::<OuroborosSyncConfig>()?;
    m.add_class::<ValidationResult>()?;
    m.add_class::<OuroborosSync>()?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sync_with(config: OuroborosSyncConfig) -> OuroborosSync {
        // Built directly: OuroborosSync::new returns a PyErr on failure, and
        // the extension-module build does not link libpython into tests.
        config.validate().expect("test config must be valid");
        OuroborosSync {
            config,
            blockchain: Vec::new(),
            stability_history: Vec::new(),
        }
    }

    fn config(threshold: f64, window: usize, depth: usize) -> OuroborosSyncConfig {
        OuroborosSyncConfig {
            ergotropy_threshold: threshold,
            stability_window: window,
            max_recursion_depth: depth,
        }
    }

    /// Append blocks with the given ergotropies; return each add_block result.
    fn extend(sync: &mut OuroborosSync, ergotropies: &[f64]) -> Vec<bool> {
        let mut results = Vec::new();
        for &ergotropy in ergotropies {
            let (index, previous_hash) = match sync.blockchain.last() {
                Some(last) => (last.index + 1, last.hash.clone()),
                None => (0, "0".to_string()),
            };
            let block = AethelBlock::new(
                index,
                1000.0 + index as f64,
                format!("d{index}"),
                previous_hash,
                ergotropy,
            );
            results.push(sync.push_validated(block));
        }
        results
    }

    #[test]
    fn default_config_is_valid() {
        assert!(OuroborosSyncConfig::default().validate().is_ok());
    }

    #[test]
    fn config_rejects_settings_that_disable_checks() {
        assert!(config(f64::NAN, 10, 5).validate().is_err());
        assert!(config(f64::INFINITY, 10, 5).validate().is_err());
        assert!(config(f64::NEG_INFINITY, 10, 5).validate().is_err());
        assert!(config(0.5, 0, 5).validate().is_err());
        assert!(config(0.5, 10, 0).validate().is_err());
        assert!(config(0.5, 1, 1).validate().is_ok());
    }

    #[test]
    fn stable_chain_is_accepted_and_swing_rejected() {
        // Positive and negative control for the stability check.
        let mut sync = sync_with(config(0.5, 10, 5));
        assert_eq!(extend(&mut sync, &[1.0, 1.0, 1.0]), vec![true, true, true]);
        assert_eq!(extend(&mut sync, &[50.0]), vec![false]);
        assert_eq!(sync.get_chain_length(), 3);
    }

    #[test]
    fn non_finite_ergotropy_is_rejected() {
        for bad in [f64::INFINITY, f64::NEG_INFINITY, f64::NAN] {
            let mut sync = sync_with(config(0.5, 10, 5));
            assert_eq!(extend(&mut sync, &[bad]), vec![false], "{bad} accepted");
            assert_eq!(sync.get_chain_length(), 0);
        }
    }

    #[test]
    fn infinite_ergotropy_cannot_disable_stability() {
        // Regression: an inf genesis block used to make every later deviation
        // inf <= inf, so 50 and 1e9 were accepted after it.
        let mut sync = sync_with(config(0.5, 10, 5));
        assert_eq!(extend(&mut sync, &[f64::INFINITY]), vec![false]);
        assert_eq!(
            extend(&mut sync, &[1.0, 1.0, 50.0]),
            vec![true, true, false]
        );
    }

    #[test]
    fn tampered_block_fails_hash_check() {
        let mut sync = sync_with(config(0.5, 10, 5));
        let mut block = AethelBlock::new(0, 1.0, "data".into(), "0".into(), 1.0);
        block.ergotropy = 100.0;
        assert!(!sync.validate_block(&block).hash_check);
    }

    #[test]
    fn shifted_field_boundaries_hash_differently() {
        // Regression: version 1 hashed these two blocks identically.
        let a = AethelBlock::new(0, 1.5, "5x".into(), "0".into(), 1.0);
        let b = AethelBlock::new(0, 1.55, "x".into(), "0".into(), 1.0);
        assert_ne!(a.hash, b.hash);
        let c = AethelBlock::new(1, 2.0, "ab".into(), "c".into(), 1.0);
        let d = AethelBlock::new(1, 2.0, "a".into(), "bc".into(), 1.0);
        assert_ne!(c.hash, d.hash, "data/previous_hash boundary must matter");
        let mut tampered = a.clone();
        tampered.timestamp = 1.55;
        tampered.data = "x".into();
        assert!(!tampered.verify_hash());
    }

    #[test]
    fn hash_is_stable_for_a_known_block() {
        // Pins the version 2 encoding; changing it changes every block hash.
        // Value cross-checked against an independent Python implementation
        // (tests/test_ouroboros_fail_closed.py::TestHashEncodingV2).
        let block = AethelBlock::new(0, 1000.0, "genesis".into(), "0".into(), 0.8);
        assert_eq!(
            block.hash,
            "cf11034fd59c2f4275100eed3816002c58fc527fda0e52f14962b128aabd8f65"
        );
    }

    #[test]
    fn non_finite_timestamp_is_rejected() {
        let mut sync = sync_with(config(0.5, 10, 5));
        for bad in [f64::NAN, f64::INFINITY] {
            let block = AethelBlock::new(0, bad, "x".into(), "0".into(), 1.0);
            assert!(!sync.validate_block(&block).valid);
        }
    }

    #[test]
    fn index_overflow_does_not_wrap() {
        // Regression: last.index + 1 wrapped to 0 in release builds.
        let mut sync = sync_with(config(0.5, 10, 5));
        let last = AethelBlock::new(u64::MAX, 1.0, "x".into(), "0".into(), 1.0);
        sync.blockchain.push(last.clone());
        sync.stability_history.push(1.0);
        let wrapped = AethelBlock::new(0, 2.0, "y".into(), last.hash.clone(), 1.0);
        let result = sync.validate_block(&wrapped);
        assert!(!result.valid);
        assert!(!result.chain_check);
    }

    #[test]
    fn wrong_previous_hash_is_rejected() {
        let mut sync = sync_with(config(0.5, 10, 5));
        assert_eq!(extend(&mut sync, &[1.0]), vec![true]);
        let block = AethelBlock::new(1, 2.0, "y".into(), "not-the-hash".into(), 1.0);
        assert!(!sync.push_validated(block));
    }
}
