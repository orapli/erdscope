package models

import (
	"time"

	"gorm.io/gorm"
)

type User struct {
	gorm.Model
	Email   string `gorm:"uniqueIndex;not null" json:"email"`
	Name    *string
	Profile Profile
	Orders  []Order
}

type Profile struct {
	ID     uint `gorm:"primaryKey"`
	UserID uint `gorm:"uniqueIndex"`
	Bio    string
}

type Order struct {
	gorm.Model
	UserID   uint `gorm:"index;not null"`
	User     User
	PlacedAt time.Time
	Products []Product `gorm:"many2many:order_products"`
}

type Product struct {
	ID    uint    `gorm:"primaryKey"`
	Title string  `gorm:"column:name;not null"` // shown in the shop
	Price float64 `gorm:"not null"`
	Cache string  `gorm:"-"`
}

func (Product) TableName() string {
	return "shop_products"
}

// Not a model: neither gorm.Model nor a gorm tag.
type Page struct {
	Number int
	Size   int
}
