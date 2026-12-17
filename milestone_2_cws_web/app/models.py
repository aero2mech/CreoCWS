from datetime import datetime
from sqlalchemy import Column, DateTime, ForeignKey, Integer, JSON, String, Text, create_engine
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

# 1. Read-only / shared connection to Milestone 1 Independent PDM database
PDM_DB_PATH = r"sqlite:///H:/UniversalCWS/milestone_1_pdm_packages/pdm_m1.db"
pdm_engine = create_engine(PDM_DB_PATH, connect_args={"check_same_thread": False})
PdmSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=pdm_engine)

# 2. Isolated Milestone 2 CWS Web & Queue database
CWS_DB_PATH = r"sqlite:///H:/UniversalCWS/milestone_2_cws_web/cws_m2.db"
cws_engine = create_engine(CWS_DB_PATH, connect_args={"check_same_thread": False})
CwsSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=cws_engine)

Base = declarative_base()


class ConfigBatch(Base):
    __tablename__ = "config_batches"

    id = Column(Integer, primary_key=True, index=True)
    batch_code = Column(String(64), unique=True, index=True, nullable=False)  # e.g., CW00031389
    base_item_number = Column(String(64), nullable=False)
    base_revision = Column(String(16), nullable=False)
    execution_mode = Column(String(32), default="CAD")  # PDM_ONLY or CAD
    source = Column(String(32), default="CWS_WEB")      # CWS_WEB, SAP_XML, AI_AGENT
    created_at = Column(DateTime, default=datetime.utcnow)

    orders = relationship("BatchOrder", back_populates="batch", cascade="all, delete-orphan")


class BatchOrder(Base):
    __tablename__ = "batch_orders"

    id = Column(Integer, primary_key=True, index=True)
    batch_id = Column(Integer, ForeignKey("config_batches.id"), nullable=False)
    order_seq = Column(String(32), nullable=False)          # e.g., 1-010, 2-010
    configured_object_id = Column(String(128), default="")  # e.g., Sim:CW00031389-1-010-MNT-PLT-001/A
    parameters = Column(JSON, default=dict)                 # {"LENGTH": "150", "WIDTH": "80", ...}
    pdm_status = Column(String(32), default="PENDING")      # VALIDATED_PDM, FAILED_PDM
    validation_errors = Column(JSON, default=list)          # List of boundary failure explanations
    cad_status = Column(String(32), default="SKIPPED")      # SKIPPED (PDM_ONLY), QUEUED, PROCESSING, COMPLETED, FAILED
    sap_xml_key = Column(String(256), default="")           # S3 key for <Z1CUVLM> XML
    creo_xml_key = Column(String(256), default="")          # S3 key for PTC <ParamXML>
    output_zip_key = Column(String(256), default="")        # S3 key for published ZIP (populated by M3 worker)
    worker_log = Column(Text, default="")
    updated_at = Column(DateTime, default=datetime.utcnow)

    batch = relationship("ConfigBatch", back_populates="orders")


def init_cws_db():
    Base.metadata.create_all(bind=cws_engine)