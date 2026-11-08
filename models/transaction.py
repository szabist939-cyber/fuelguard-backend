from pydantic import BaseModel, Field, model_validator
from math import isclose
from typing import Optional
from enum import Enum
from datetime import datetime


class PaymentMethod(str, Enum):
    CASH    = "cash"
    CARD    = "card"
    WALLET  = "wallet"
    QR_PAY  = "qr_pay"


class TransactionStatus(str, Enum):
    PENDING   = "pending"
    COMPLETED = "completed"
    FAILED    = "failed"
    REFUNDED  = "refunded"


class TransactionCreate(BaseModel):
    session_id: str
    nozzle_id: str
    user_id: str
    vehicle_id: Optional[str] = None
    fuel_type: str
    litres_dispensed: float = Field(gt=0, allow_inf_nan=False)
    price_per_litre: float = Field(gt=0, allow_inf_nan=False)
    payment_method: PaymentMethod = PaymentMethod.CASH
    employee_id: Optional[str] = None
    flowmeter_litres: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    dispenser_litres: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    tamper_detected: bool = False

    @model_validator(mode="after")
    def validate_sensor_pair(self):
        if (self.flowmeter_litres is None) != (self.dispenser_litres is None):
            raise ValueError("Supply both flowmeter_litres and dispenser_litres, or neither")
        if self.dispenser_litres is not None and not isclose(
            self.dispenser_litres, self.litres_dispensed, rel_tol=0, abs_tol=0.001
        ):
            raise ValueError("Dispensed litres must match the dispenser reading")
        return self


class TransactionResponse(BaseModel):
    id: str
    session_id: str
    nozzle_id: str
    user_id: str
    vehicle_id: Optional[str] = None
    fuel_type: str
    litres_dispensed: float
    price_per_litre: float
    total_amount: float
    payment_method: PaymentMethod
    status: TransactionStatus
    employee_id: Optional[str] = None
    station_id: Optional[str] = None
    receipt_url: Optional[str] = None
    evidence_url: Optional[str] = None
    is_flagged: bool = False
    flowmeter_litres: Optional[float] = None
    dispenser_litres: Optional[float] = None
    discrepancy_percent: Optional[float] = None
    tamper_detected: bool = False
    fraud_analysis_status: Optional[str] = None
    created_at: Optional[datetime] = None


class PriceUpdate(BaseModel):
    price_per_litre: float = Field(gt=0)
    reason: Optional[str] = None


class CurrentPrice(BaseModel):
    fuel_type: str
    price_per_litre: float
    station_id: Optional[str] = None
    effective_from: Optional[datetime] = None


class PriceUpdateRequest(BaseModel):
    fuel_type: str
    price_per_litre: float = Field(gt=0)
    station_id: Optional[str] = None
