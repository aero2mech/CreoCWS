from datetime import datetime
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    create_engine,
    text,
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

DB_PATH = r"sqlite:///H:/UniversalCWS/milestone_1_pdm_packages/pdm_m1.db"
engine = create_engine(DB_PATH, connect_args={"check_same_thread": False})
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class ItemType(Base):
    __tablename__ = "item_types"

    code = Column(String(16), primary_key=True, index=True)  # e.g., TBL, CHR, PST, GEN
    name = Column(String(64), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class Material(Base):
    __tablename__ = "materials"

    id = Column(Integer, primary_key=True, index=True)
    code = Column(String(64), unique=True, index=True, nullable=False)   # e.g., IS2062_E250, SS304
    name = Column(String(128), nullable=False)                           # e.g., Mild Steel IS2062 E250
    category = Column(String(64), default="METAL")                       # METAL, POLYMER, WOOD, COMPOSITE
    density_kg_m3 = Column(Float, nullable=True)                         # e.g., 7850.0
    notes = Column(Text, default="")
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class BaseObject(Base):
    __tablename__ = "base_objects"

    id = Column(Integer, primary_key=True, index=True)
    item_number = Column(String(64), unique=True, index=True, nullable=False)
    revision = Column(String(16), default="A", nullable=False)
    item_type = Column(String(16), default="GEN", nullable=True)
    short_desc = Column(String(128), default="", nullable=True)
    long_desc = Column(Text, default="", nullable=True)
    name = Column(String(128), nullable=False)
    description = Column(Text, default="")
    lifecycle_state = Column(String(32), default="RELEASED")
    created_at = Column(DateTime, default=datetime.utcnow)

    attributes = relationship("PdmAttribute", back_populates="base_object", cascade="all, delete-orphan")
    packages = relationship("CadPackage", back_populates="base_object", cascade="all, delete-orphan")


class PdmAttribute(Base):
    __tablename__ = "pdm_attributes"

    id = Column(Integer, primary_key=True, index=True)
    base_object_id = Column(Integer, ForeignKey("base_objects.id"), nullable=False)
    attr_name = Column(String(64), nullable=False)
    data_type = Column(String(24), default="FLOAT")
    default_value = Column(String(128), default="")
    min_value = Column(String(64), nullable=True)
    max_value = Column(String(64), nullable=True)
    allowed_values = Column(JSON, default=list)
    required = Column(Boolean, default=True)

    base_object = relationship("BaseObject", back_populates="attributes")


class CadPackage(Base):
    __tablename__ = "cad_packages"

    id = Column(Integer, primary_key=True, index=True)
    base_object_id = Column(Integer, ForeignKey("base_objects.id"), nullable=False)
    package_name = Column(String(128), nullable=False)
    s3_key = Column(String(256), nullable=False)
    top_model = Column(String(128), default="")
    discovered_files = Column(JSON, default=list)
    drawing_map = Column(JSON, default=dict)
    cad_options = Column(JSON, default=dict)
    audit_warnings = Column(JSON, default=list)
    uploaded_at = Column(DateTime, default=datetime.utcnow)

    base_object = relationship("BaseObject", back_populates="packages")


def ensure_commodity_columns():
    with engine.begin() as conn:
        cols = {row[1] for row in conn.execute(text("PRAGMA table_info(base_objects)")).fetchall()}
        if "item_type" not in cols:
            conn.execute(text("ALTER TABLE base_objects ADD COLUMN item_type VARCHAR(16) DEFAULT 'GEN'"))
        if "short_desc" not in cols:
            conn.execute(text("ALTER TABLE base_objects ADD COLUMN short_desc VARCHAR(128) DEFAULT ''"))
        if "long_desc" not in cols:
            conn.execute(text("ALTER TABLE base_objects ADD COLUMN long_desc TEXT DEFAULT ''"))


def seed_default_materials():
    db = SessionLocal()
    try:
        if db.query(Material).count() == 0:
            defaults = [
                Material(code="IS2062_E250", name="Mild Steel IS2062 E250", category="METAL", density_kg_m3=7850.0, notes="Structural plate"),
                Material(code="SS304", name="Stainless Steel 304", category="METAL", density_kg_m3=8000.0, notes="Corrosion-resistant"),
                Material(code="AL6061_T6", name="Aluminium 6061-T6", category="METAL", density_kg_m3=2700.0, notes="Lightweight alloy"),
            ]
            db.add_all(defaults)
            db.commit()
    finally:
        db.close()


def init_db():
    Base.metadata.create_all(bind=engine)
    ensure_commodity_columns()
    seed_default_materials()